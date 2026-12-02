"""Usage Notification Service — 80%, 90%, 100% threshold alerts.

Checks capacity thresholds inside settle_call_usage (post-call persistence),
ensures single-delivery per billing cycle via Redis + PostgreSQL deduplication,
clears warning markers when capacity increases (add-on credit or plan upgrade),
and delivers notifications via WebhookEndpoint and EmailService.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.ids import new_id
from app.core.time import utcnow
from app.models.enums import (
    MinuteGrantStatus,
    MinuteLedgerEntryType,
    UserStatus,
    WebhookDeliveryStatus,
)
from app.models.minute_grant import MinuteGrant
from app.models.minute_ledger import MinuteLedger
from app.models.organization import Organization
from app.models.quota_warning_notification import QuotaWarningNotification
from app.models.role import Role
from app.models.subscription import Subscription
from app.models.user import User
from app.models.webhook_delivery import WebhookDelivery
from app.models.webhook_endpoint import WebhookEndpoint
from app.services.email_service import EmailMessage, email_service

logger = logging.getLogger(__name__)

THRESHOLDS = [80, 90, 100]


def key_quota_warned(org_id: str, cycle_id: str, threshold: int) -> str:
    """Redis key marking that a warning has fired for this cycle."""
    return f"org:{org_id}:quota:warned:{cycle_id}:{threshold}"


async def get_org_cycle_id(db: AsyncSession, organization_id: str, now: datetime | None = None) -> str:
    """Extract standard cycle_id string (e.g. '2026-10') from active subscription."""
    current_time = now or utcnow()
    sub_stmt = select(Subscription.current_period_start).where(
        Subscription.organization_id == organization_id
    )
    period_start = (await db.execute(sub_stmt)).scalar_one_or_none()
    if period_start is not None:
        return period_start.strftime("%Y-%m")
    return current_time.strftime("%Y-%m")


async def calculate_org_capacity_and_usage(
    db: AsyncSession,
    organization_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """
    Computes total capacity seconds, total used seconds, remaining seconds,
    and percent used for an organization in its current billing cycle.
    """
    current_time = now or utcnow()

    # 1. Fetch Subscription & Plan
    sub_stmt = (
        select(Subscription)
        .options(selectinload(Subscription.plan))
        .where(Subscription.organization_id == organization_id)
    )
    sub = (await db.execute(sub_stmt)).scalar_one_or_none()

    if sub and sub.plan:
        if sub.plan.max_minutes_per_month == -1:
            plan_total_s = -1
        else:
            plan_total_s = int(sub.plan.max_minutes_per_month) * 60
        period_start = sub.current_period_start or datetime(current_time.year, current_time.month, 1)
        period_end = sub.current_period_end
    else:
        # Default Starter: 1,500 min = 90,000s
        plan_total_s = 90000
        period_start = datetime(current_time.year, current_time.month, 1)
        period_end = None

    # Unlimited plans have no quota depletion
    if plan_total_s == -1:
        return {
            "is_unlimited": True,
            "plan_total_s": -1,
            "plan_used_s": 0,
            "addon_total_s": 0,
            "addon_used_s": 0,
            "addon_remaining_s": 0,
            "total_capacity_s": -1,
            "total_used_s": 0,
            "total_remaining_s": 999999999,
            "percent_used": 0.0,
            "period_start": period_start,
            "period_end": period_end,
        }

    # 2. Used plan seconds in current billing cycle
    used_plan_stmt = select(
        func.coalesce(func.sum(func.abs(MinuteLedger.seconds_delta)), 0)
    ).where(
        MinuteLedger.organization_id == organization_id,
        MinuteLedger.entry_type == MinuteLedgerEntryType.PLAN_USAGE,
        MinuteLedger.created_at >= period_start,
    )
    used_plan_s = int((await db.execute(used_plan_stmt)).scalar_one() or 0)

    # 3. Active add-on grants (total granted and remaining unspent)
    grants_stmt = (
        select(MinuteGrant)
        .where(
            MinuteGrant.organization_id == organization_id,
            MinuteGrant.status == MinuteGrantStatus.ACTIVE,
            or_(MinuteGrant.expires_at.is_(None), MinuteGrant.expires_at > current_time),
        )
    )
    active_grants = list((await db.execute(grants_stmt)).scalars().all())

    addon_total_s = sum(g.seconds_granted for g in active_grants)
    addon_remaining_s = sum(max(0, g.seconds_granted - g.seconds_used) for g in active_grants)
    addon_used_s = sum(g.seconds_used for g in active_grants)

    total_capacity_s = plan_total_s + addon_total_s
    plan_remaining_s = max(0, plan_total_s - used_plan_s)
    total_remaining_s = plan_remaining_s + addon_remaining_s

    total_used_s = used_plan_s + addon_used_s
    if total_capacity_s > 0:
        percent_used = round((total_used_s / total_capacity_s) * 100.0, 1)
    else:
        percent_used = 100.0

    return {
        "is_unlimited": False,
        "plan_total_s": plan_total_s,
        "plan_used_s": used_plan_s,
        "addon_total_s": addon_total_s,
        "addon_used_s": addon_used_s,
        "addon_remaining_s": addon_remaining_s,
        "total_capacity_s": total_capacity_s,
        "total_used_s": total_used_s,
        "total_remaining_s": total_remaining_s,
        "percent_used": percent_used,
        "period_start": period_start,
        "period_end": period_end,
    }


async def check_and_dispatch_usage_warnings(
    db: AsyncSession,
    redis: Redis | None,
    organization_id: str,
    cycle_id: str | None = None,
) -> list[int]:
    """
    Evaluates 80%, 90%, 100% capacity thresholds for an organization.
    If a threshold is reached and has not fired yet this cycle:
      - Sets marker in Redis and persists row in PostgreSQL.
      - Dispatches customer webhook (usage.threshold_80, _90, _100).
      - Sends alert email to org admins.
    Returns list of triggered thresholds (e.g. [80]).
    """
    now = utcnow()
    active_cycle = cycle_id or await get_org_cycle_id(db, organization_id, now)

    stats = await calculate_org_capacity_and_usage(db, organization_id, now)
    if stats["is_unlimited"]:
        return []

    pct_used = stats["percent_used"]
    remaining_min = round(stats["total_remaining_s"] / 60.0, 1)

    triggered: list[int] = []

    for threshold in THRESHOLDS:
        if pct_used >= threshold:
            r_key = key_quota_warned(organization_id, active_cycle, threshold)
            already_warned = False

            # 1. Fast check Redis
            if redis is not None:
                try:
                    if await redis.exists(r_key):
                        already_warned = True
                except Exception as r_err:
                    logger.debug("Redis warning check failed: %s", r_err)

            # 2. Authoritative check PostgreSQL (defense against Redis restarts)
            if not already_warned:
                db_warn = (
                    await db.execute(
                        select(QuotaWarningNotification.id).where(
                            QuotaWarningNotification.organization_id == organization_id,
                            QuotaWarningNotification.cycle_id == active_cycle,
                            QuotaWarningNotification.threshold_pct == threshold,
                        )
                    )
                ).scalar_one_or_none()
                if db_warn is not None:
                    already_warned = True
                    # Re-populate Redis key
                    if redis is not None:
                        try:
                            await redis.set(r_key, "1", ex=86400 * 35)
                        except Exception:
                            pass

            if already_warned:
                continue

            # 3. Record warning in Redis and DB
            if redis is not None:
                try:
                    await redis.set(r_key, "1", ex=86400 * 35)
                except Exception as r_set_err:
                    logger.warning("Failed to store warning key in Redis: %s", r_set_err)

            notification_row = QuotaWarningNotification(
                id=new_id(),
                organization_id=organization_id,
                cycle_id=active_cycle,
                threshold_pct=threshold,
                created_at=now,
            )
            db.add(notification_row)
            await db.commit()

            # 4. Dispatch Webhook & Email
            event_name = f"usage.threshold_{threshold}"
            await _dispatch_threshold_webhook(
                db=db,
                organization_id=organization_id,
                event_name=event_name,
                threshold=threshold,
                percent_used=pct_used,
                remaining_minutes=remaining_min,
                timestamp=now.isoformat(),
            )
            await _dispatch_threshold_email(
                db=db,
                organization_id=organization_id,
                threshold=threshold,
                percent_used=pct_used,
                remaining_minutes=remaining_min,
            )

            triggered.append(threshold)
            logger.info(
                "Dispatched quota warning %s for org %s (percent_used=%.1f%%, remaining=%.1f min)",
                event_name, organization_id, pct_used, remaining_min,
            )

    return triggered


async def clear_usage_warning_markers(
    db: AsyncSession,
    redis: Redis | None,
    organization_id: str,
    cycle_id: str | None = None,
) -> list[int]:
    """
    Clears warning markers when capacity increases (credit or upgrade) and usage falls below
    a threshold, allowing warnings to fire again as usage climbs.
    Returns list of cleared threshold percentages.
    """
    now = utcnow()
    active_cycle = cycle_id or await get_org_cycle_id(db, organization_id, now)

    stats = await calculate_org_capacity_and_usage(db, organization_id, now)
    if stats["is_unlimited"]:
        new_pct = 0.0
    else:
        new_pct = stats["percent_used"]

    cleared: list[int] = []

    for threshold in THRESHOLDS:
        if new_pct < threshold:
            r_key = key_quota_warned(organization_id, active_cycle, threshold)
            # Remove from Redis
            if redis is not None:
                try:
                    await redis.delete(r_key)
                except Exception:
                    pass

            # Remove from PostgreSQL
            stmt = select(QuotaWarningNotification).where(
                QuotaWarningNotification.organization_id == organization_id,
                QuotaWarningNotification.cycle_id == active_cycle,
                QuotaWarningNotification.threshold_pct == threshold,
            )
            existing = (await db.execute(stmt)).scalars().all()
            if existing:
                for row in existing:
                    await db.delete(row)
                await db.commit()
                cleared.append(threshold)
                logger.info(
                    "Cleared quota warning marker for %d%% on org %s (new usage=%.1f%%)",
                    threshold, organization_id, new_pct,
                )

    return cleared


# ── Internal Notification Delivery ───────────────────────────────────────────


async def _dispatch_threshold_webhook(
    db: AsyncSession,
    organization_id: str,
    event_name: str,
    threshold: int,
    percent_used: float,
    remaining_minutes: float,
    timestamp: str,
) -> None:
    """Deliver webhook event to customer's registered WebhookEndpoints."""
    stmt = select(WebhookEndpoint).where(
        WebhookEndpoint.organization_id == organization_id,
        WebhookEndpoint.is_active.is_(True),
    )
    endpoints = list((await db.execute(stmt)).scalars().all())
    matching = [
        ep for ep in endpoints
        if not ep.events or "*" in ep.events or event_name in ep.events
    ]
    if not matching:
        return

    payload: dict[str, Any] = {
        "event": event_name,
        "threshold_percentage": threshold,
        "percent_used": percent_used,
        "remaining_minutes": remaining_minutes,
        "purchase_url": "/billing/minute-packs",
        "organization_id": organization_id,
        "timestamp": timestamp,
    }

    delivery_ids: list[str] = []
    for ep in matching:
        d = WebhookDelivery(
            id=new_id(),
            webhook_endpoint_id=ep.id,
            event_type=event_name,
            payload=payload,
            status=WebhookDeliveryStatus.PENDING,
            attempt_count=0,
        )
        db.add(d)
        delivery_ids.append(d.id)

    await db.commit()

    from app.tasks.post_call_tasks import _deliver_webhook_async
    for d_id in delivery_ids:
        try:
            await _deliver_webhook_async(d_id, db)
        except Exception as exc:
            logger.warning("Error delivering webhook %s: %s", d_id, exc)


async def _dispatch_threshold_email(
    db: AsyncSession,
    organization_id: str,
    threshold: int,
    percent_used: float,
    remaining_minutes: float,
) -> None:
    """Deliver warning email to organization administrators."""
    org_stmt = select(Organization.name).where(Organization.id == organization_id)
    org_name = (await db.execute(org_stmt)).scalar_one_or_none() or "Your Organization"

    admin_stmt = (
        select(User.email, User.full_name)
        .join(Role, User.role_id == Role.id)
        .where(
            User.organization_id == organization_id,
            Role.name.in_(["OWNER", "ADMIN"]),
            User.status == UserStatus.ACTIVE,
        )
        .limit(3)
    )
    admins = list((await db.execute(admin_stmt)).all())

    for email, full_name in admins:
        msg = EmailMessage(
            to_email=email,
            to_name=full_name,
            subject=f"[{org_name}] Alert: {threshold}% of Call Minutes Capacity Used",
            html_body=(
                f"<p>Hello {full_name or 'there'},</p>"
                f"<p>Your calling quota has reached <strong>{threshold}%</strong> of total capacity "
                f"(current usage: {percent_used}%).</p>"
                f"<p>You have approximately <strong>{remaining_minutes} minutes remaining</strong>.</p>"
                f"<p>To ensure active calls and campaigns continue without interruption, please visit "
                f"<a href='/billing/minute-packs'>Add-on Minute Packs</a> to top up your balance.</p>"
            ),
            text_body=(
                f"Hello {full_name or 'there'},\n\n"
                f"Your calling quota has reached {threshold}% of total capacity (current usage: {percent_used}%).\n"
                f"You have approximately {remaining_minutes} minutes remaining.\n\n"
                f"To top up, visit /billing/minute-packs.\n"
            ),
        )
        try:
            await email_service.send(msg)
        except Exception as mail_err:
            logger.warning("Failed to dispatch quota email to %s: %s", email, mail_err)
