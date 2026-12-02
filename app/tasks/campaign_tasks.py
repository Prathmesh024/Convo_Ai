"""
Celery tasks for outbound campaign pacing, calling-window enforcement, DNC
filtering, and Exotel/Twilio/Plivo call initiation (Section 7).

Queue: ``campaigns``
Pacing: Maximum 2 calls/second per campaign using ``countdown`` offsets.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from redis.asyncio import Redis
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.celery_app import celery_app, run_async, task_redis
from app.config import settings
from app.core.ids import new_id
from app.core.time import utcnow
from app.database import task_session
from app.models import (
    Agent,
    Call,
    Campaign,
    CampaignContact,
    Contact,
    ExotelContact,
    PhoneNumber,
    SuppressionEntry,
)
from app.models.enums import (
    CallDirection,
    CallStatus,
    CampaignContactStatus,
    CampaignStatus,
    CarrierStatus,
    ContactStatus,
)
from app.services.plan_limit_service import PlanLimitError, PlanLimitService
from app.services.quota_meter_service import QuotaMeterService
from app.telephony import dial_outbound_call

logger = logging.getLogger(__name__)

_FALLBACK_TZ_OFFSETS: dict[str, timezone] = {
    "asia/kolkata": timezone(timedelta(hours=5, minutes=30)),
    "asia/calcutta": timezone(timedelta(hours=5, minutes=30)),
    "utc": timezone.utc,
    "etc/utc": timezone.utc,
}


def _resolve_tz(tz_name: str | None) -> Any:
    name = (tz_name or settings.DEFAULT_TIMEZONE or "Asia/Kolkata").strip()
    try:
        return ZoneInfo(name)
    except Exception:
        return _FALLBACK_TZ_OFFSETS.get(name.lower(), timezone(timedelta(hours=5, minutes=30)))


def is_within_calling_window(campaign: Campaign, now_utc: datetime | None = None) -> bool:
    """
    Evaluate whether ``now_utc`` falls inside the campaign's configured
    ``start_date``, ``start_time``, ``calling_days``, and ``calling_window_start``/``end``
    in the campaign's local timezone (default ``Asia/Kolkata``).
    """
    raw_now = now_utc or utcnow()
    aware_utc = raw_now.replace(tzinfo=timezone.utc) if raw_now.tzinfo is None else raw_now.astimezone(timezone.utc)
    local_dt = aware_utc.astimezone(_resolve_tz(campaign.timezone))

    if campaign.start_date is not None:
        if local_dt.date() < campaign.start_date:
            return False
        if local_dt.date() == campaign.start_date and campaign.start_time is not None:
            if local_dt.time() < campaign.start_time:
                return False

    if campaign.calling_days:
        allowed_days = {str(d).strip().lower()[:3] for d in campaign.calling_days if str(d).strip()}
        current_day = local_dt.strftime("%a").lower()[:3]
        if allowed_days and current_day not in allowed_days:
            return False

    if campaign.calling_window_start is not None and campaign.calling_window_end is not None:
        local_time = local_dt.time()
        start_t = campaign.calling_window_start
        end_t = campaign.calling_window_end
        if start_t <= end_t:
            if not (start_t <= local_time <= end_t):
                return False
        else:
            # Overnight window (e.g. 22:00 -> 06:00)
            if not (local_time >= start_t or local_time <= end_t):
                return False

    return True


async def get_org_average_call_duration_s(
    db: AsyncSession,
    organization_id: str,
    default_s: int = 180,
) -> int:
    """
    Computes the organization's average duration across its last 20 completed calls.
    Defaults to 180 seconds if no completed calls exist yet.
    """
    stmt = (
        select(Call.duration_sec)
        .where(
            Call.organization_id == organization_id,
            Call.status == CallStatus.COMPLETED,
            Call.duration_sec.is_not(None),
            Call.duration_sec > 0,
        )
        .order_by(Call.created_at.desc())
        .limit(20)
    )
    durations = list((await db.execute(stmt)).scalars().all())
    if not durations:
        return default_s
    return max(1, int(round(sum(durations) / len(durations))))


async def _tick_active_campaigns_async(
    db: AsyncSession,
    redis: Redis | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """
    Scan ``SCHEDULED`` and ``RUNNING`` campaigns, promote due scheduled campaigns,
    complete finished campaigns, and dispatch due ``QUEUED`` contacts paced at
    at most 2 calls/second per campaign.
    """
    current_time = now or utcnow()
    stmt = select(Campaign).where(
        Campaign.status.in_([CampaignStatus.SCHEDULED, CampaignStatus.RUNNING])
    )
    campaigns = list((await db.execute(stmt)).scalars().all())

    checked = 0
    dispatched = 0
    completed = 0

    for campaign in campaigns:
        checked += 1

        if campaign.status == CampaignStatus.SCHEDULED:
            if is_within_calling_window(campaign, current_time):
                campaign.status = CampaignStatus.RUNNING
                campaign.updated_at = current_time
            else:
                continue

        # Quota Gate: check live quota before queueing calls
        if redis is not None and campaign.status == CampaignStatus.RUNNING:
            avg_call_s = await get_org_average_call_duration_s(db, campaign.organization_id, default_s=180)
            meter = QuotaMeterService(redis)
            avail_s = await meter.available(campaign.organization_id)
            if avail_s < avg_call_s:
                logger.warning(
                    "Tick gate: Campaign %s quota depleted (available %ds < avg %ds). Pausing as PAUSED_QUOTA.",
                    campaign.id, avail_s, avg_call_s,
                )
                campaign.status = CampaignStatus.PAUSED_QUOTA
                campaign.pause_reason = "quota"
                campaign.updated_at = current_time
                continue

        # Count active and queued contacts for this campaign
        status_counts_stmt = (
            select(CampaignContact.status, func.count(CampaignContact.id))
            .where(CampaignContact.campaign_id == campaign.id)
            .group_by(CampaignContact.status)
        )
        status_counts = dict((await db.execute(status_counts_stmt)).all())

        queued_total = int(status_counts.get(CampaignContactStatus.QUEUED, 0))
        active_total = int(status_counts.get(CampaignContactStatus.DIALING, 0)) + int(
            status_counts.get(CampaignContactStatus.IN_PROGRESS, 0)
        )

        # Auto-complete campaign when no QUEUED, DIALING, or IN_PROGRESS contacts remain
        if queued_total == 0 and active_total == 0 and (campaign.total_contacts or 0) > 0:
            campaign.status = CampaignStatus.COMPLETED
            campaign.updated_at = current_time
            completed += 1
            continue

        if not is_within_calling_window(campaign, current_time):
            continue

        max_conc = max(1, int(campaign.max_concurrency or 5))
        available_slots = max(0, max_conc - active_total)
        if available_slots <= 0:
            continue

        due_stmt = (
            select(CampaignContact)
            .where(
                CampaignContact.campaign_id == campaign.id,
                CampaignContact.status == CampaignContactStatus.QUEUED,
                or_(
                    CampaignContact.next_attempt_at.is_(None),
                    CampaignContact.next_attempt_at <= current_time,
                ),
            )
            .order_by(CampaignContact.next_attempt_at.asc().nullsfirst(), CampaignContact.created_at.asc())
            .limit(available_slots)
        )
        due_contacts = list((await db.execute(due_stmt)).scalars().all())

        for idx, cc in enumerate(due_contacts):
            # Pace at max 2 calls/second per campaign (Section 7)
            countdown_sec = idx // 2
            dial_contact.apply_async(args=[cc.id], countdown=countdown_sec, queue="campaigns")
            dispatched += 1

    await db.commit()
    return {
        "checked_campaigns": checked,
        "dispatched_contacts": dispatched,
        "completed_campaigns": completed,
    }


async def _dial_contact_async(
    campaign_contact_id: str,
    db: AsyncSession,
    redis: Redis,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """
    Execute a single campaign contact dial attempt:
      1. Validate campaign is RUNNING & within calling window.
      2. Check DNC list (SuppressionEntry, ContactStatus.DO_NOT_CALL, ExotelContact DND).
      3. Check subscription status, monthly calls limit, and acquire org concurrency slot.
      4. Create ``Call`` row and invoke ``dial_outbound_call`` (Exotel primary).
      5. On failure, release concurrency slot and schedule retry according to ``retry_config``.
    """
    now = utcnow()
    cc = (
        await db.execute(
            select(CampaignContact)
            .options(
                selectinload(CampaignContact.campaign),
                selectinload(CampaignContact.contact),
            )
            .where(CampaignContact.id == campaign_contact_id)
        )
    ).scalar_one_or_none()

    if cc is None:
        return {"status": "NOT_FOUND", "campaign_contact_id": campaign_contact_id}

    if cc.status != CampaignContactStatus.QUEUED:
        return {"status": "SKIPPED_NOT_QUEUED", "current_status": cc.status.value}

    campaign = cc.campaign
    contact = cc.contact
    if campaign is None or contact is None:
        return {"status": "INVALID_RELATIONS", "campaign_contact_id": campaign_contact_id}

    if campaign.status != CampaignStatus.RUNNING:
        return {"status": "CAMPAIGN_NOT_RUNNING", "campaign_status": campaign.status.value}

    if not is_within_calling_window(campaign, now):
        return {"status": "OUTSIDE_CALLING_WINDOW", "campaign_contact_id": campaign_contact_id}

    # 1. Check DNC / Suppression / Carrier DND status
    is_dnc = contact.status == ContactStatus.DO_NOT_CALL or contact.deleted_at is not None
    if not is_dnc:
        supp = (
            await db.execute(
                select(SuppressionEntry.id).where(
                    SuppressionEntry.organization_id == campaign.organization_id,
                    SuppressionEntry.phone_number == contact.phone_number,
                )
            )
        ).scalar_one_or_none()
        if supp is not None:
            is_dnc = True

    if not is_dnc:
        exo_dnd = (
            await db.execute(
                select(ExotelContact.id).where(
                    ExotelContact.contact_id == contact.id,
                    ExotelContact.carrier_status.in_([CarrierStatus.DND, CarrierStatus.INVALID]),
                )
            )
        ).scalar_one_or_none()
        if exo_dnd is not None:
            is_dnc = True

    if is_dnc:
        cc.status = CampaignContactStatus.DNC_SKIPPED
        cc.updated_at = now
        await db.commit()
        return {"status": CampaignContactStatus.DNC_SKIPPED.value, "campaign_contact_id": cc.id}

    # 2. Load Agent and PhoneNumber
    agent = (
        await db.execute(
            select(Agent).where(
                Agent.id == campaign.agent_id,
                Agent.organization_id == campaign.organization_id,
                Agent.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    phone = (
        await db.execute(
            select(PhoneNumber).where(
                PhoneNumber.id == campaign.phone_number_id,
                PhoneNumber.organization_id == campaign.organization_id,
                PhoneNumber.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()

    if agent is None or phone is None:
        cc.status = CampaignContactStatus.FAILED
        cc.updated_at = now
        await db.commit()
        return {"status": "MISSING_AGENT_OR_PHONE", "campaign_contact_id": cc.id}

    # 3. PRE-DIAL GATE: Read QuotaMeterService.available(org_id)
    # If below one average call duration (org average of last 20 completed calls, default 180s),
    # pause campaign as PAUSED_QUOTA and stop dispatching.
    avg_call_s = await get_org_average_call_duration_s(db, campaign.organization_id, default_s=180)
    meter = QuotaMeterService(redis)
    avail_s = await meter.available(campaign.organization_id)

    if avail_s < avg_call_s:
        logger.warning(
            "Pre-dial gate: Campaign %s available quota (%ds) < avg call (%ds). Pausing campaign.",
            campaign.id, avail_s, avg_call_s,
        )
        # Never overwrite a campaign that is paused manually, cancelled or completed
        if campaign.status == CampaignStatus.RUNNING:
            campaign.status = CampaignStatus.PAUSED_QUOTA
            campaign.pause_reason = "quota"
            campaign.updated_at = now
            await db.commit()
        return {
            "status": "PAUSED_QUOTA",
            "reason": "quota",
            "available_seconds": avail_s,
            "required_seconds": avg_call_s,
            "campaign_contact_id": cc.id,
        }

    # 4. Enforce subscription status, monthly call limit, and concurrent call slot
    guard = PlanLimitService(db, redis)
    try:
        await guard.check_subscription_status(campaign.organization_id)
        await guard.check_monthly_calls(campaign.organization_id)
    except Exception as exc:
        logger.warning("Campaign %s paused due to plan/subscription limit: %s", campaign.id, exc)
        campaign.status = CampaignStatus.PAUSED
        campaign.updated_at = now
        await db.commit()
        return {"status": "PAUSED_LIMIT_REACHED", "reason": str(exc)}

    try:
        await guard.check_concurrent_calls(campaign.organization_id)
    except PlanLimitError:
        # Concurrency slots full right now — keep QUEUED and retry shortly
        cc.next_attempt_at = now + timedelta(seconds=15)
        cc.updated_at = now
        await db.commit()
        return {"status": "DEFERRED_CONCURRENCY", "campaign_contact_id": cc.id}

    # 5. Transition contact to DIALING and create Call row
    cc.status = CampaignContactStatus.DIALING
    cc.attempt_count = (cc.attempt_count or 0) + 1
    cc.updated_at = now

    call = Call(
        id=new_id(),
        organization_id=campaign.organization_id,
        agent_id=agent.id,
        contact_id=contact.id,
        campaign_id=campaign.id,
        phone_number_id=phone.id,
        direction=CallDirection.OUTBOUND,
        status=CallStatus.DIALING,
        from_number=phone.number,
        to_number=contact.phone_number,
        started_at=now,
    )
    db.add(call)
    cc.call_id = call.id
    await db.commit()

    # 5. Dial via provider (Exotel primary)
    try:
        sid = await dial_outbound_call(
            phone.provider,
            call_id=call.id,
            to_number=contact.phone_number,
            from_number=phone.number,
            record=bool(agent.call_recording_enabled),
            contact_id=contact.id,
            db=db,
            redis=redis,
            http_client=http_client,
        )
        call.telephony_call_sid = sid
        call.updated_at = utcnow()
        await db.commit()
        return {
            "status": CallStatus.DIALING.value,
            "call_id": call.id,
            "telephony_call_sid": sid,
            "campaign_contact_id": cc.id,
        }
    except Exception as exc:
        logger.warning("Outbound dial failed for campaign_contact %s: %s", cc.id, exc)
        await PlanLimitService.release_call_slot(redis, campaign.organization_id)
        end_time = utcnow()
        call.status = CallStatus.FAILED
        call.ended_at = end_time
        call.end_reason = str(exc)[:100]
        call.updated_at = end_time

        retry_cfg = (campaign.retry_config if isinstance(campaign.retry_config, dict) else {}) or {}
        max_retries = int(retry_cfg.get("max_retries", 2))
        interval_min = max(1, int(retry_cfg.get("interval_min", 30)))

        if cc.attempt_count <= max_retries:
            cc.status = CampaignContactStatus.QUEUED
            cc.next_attempt_at = end_time + timedelta(minutes=interval_min)
        else:
            cc.status = CampaignContactStatus.FAILED
        cc.updated_at = end_time
        await db.commit()
        return {
            "status": CallStatus.FAILED.value,
            "call_id": call.id,
            "error": str(exc),
            "campaign_contact_id": cc.id,
        }


@celery_app.task(name="app.tasks.campaign_tasks.tick_active_campaigns", queue="campaigns")
def tick_active_campaigns() -> dict[str, int]:
    """Celery Beat entrypoint: pace and dispatch due contacts across active campaigns."""

    async def _runner() -> dict[str, int]:
        async with task_session() as db, task_redis() as r:
            return await _tick_active_campaigns_async(db, redis=r)

    return run_async(_runner())


@celery_app.task(name="app.tasks.campaign_tasks.dial_contact", queue="campaigns")
def dial_contact(campaign_contact_id: str) -> dict[str, Any]:
    """Celery worker entrypoint: dial a single enrolled campaign contact."""

    async def _runner() -> dict[str, Any]:
        async with task_session() as db, task_redis() as r:
            return await _dial_contact_async(campaign_contact_id, db, r)

    return run_async(_runner())


# Alias for compatibility with VOCAI_MASTER_BUILD_PROMPT Section 2 naming
pace_campaign = tick_active_campaigns
