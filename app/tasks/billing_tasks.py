"""
Celery tasks for hourly usage rollup into ``usage_records`` (Section 7).

Queue: ``billing``
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import logging
import math
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.celery_app import celery_app, run_async, task_redis
from app.config import settings
from app.core.ids import new_id
from app.core.time import utcnow
from app.database import task_session
from app.models import Call, Organization, UsageRecord
from app.models.enums import CallStatus, MinuteGrantStatus, MinuteLedgerEntryType, MinutePackTransactionStatus
from app.models.minute_grant import MinuteGrant
from app.models.minute_ledger import MinuteLedger
from app.models.minute_pack_transaction import MinutePackTransaction
from app.models.subscription import Subscription
from app.models.subscription_feature import SubscriptionFeature
from app.redis_client import org_key
from app.services.billing_service import PaymentGateway, credit_paid_transaction, get_payment_gateway
from app.services.quota_meter_service import QuotaMeterService

logger = logging.getLogger(__name__)


def _month_bounds(period_month: str) -> tuple[datetime, datetime]:
    year_str, month_str = period_month.split("-")
    year = int(year_str)
    month = int(month_str)
    start = datetime(year, month, 1)
    if month == 12:
        end = datetime(year + 1, 1, 1)
    else:
        end = datetime(year, month + 1, 1)
    return start, end


def _estimate_cost_usd(
    *,
    llm_tokens: int,
    stt_seconds: float,
    tts_chars: int,
) -> Decimal:
    """
    Estimate AI provider cost in USD using configurable rates from ``settings``:
      * ``COST_PER_1M_LLM_TOKENS_USD`` (default $0.30 / 1M tokens for Gemini Flash)
      * ``COST_PER_STT_MINUTE_USD``    (default $0.0043 / min for Deepgram Nova-3)
      * ``COST_PER_1K_TTS_CHARS_USD``  (default $0.038 / 1k chars for Cartesia Sonic-2)
    """
    llm_rate = Decimal(str(settings.COST_PER_1M_LLM_TOKENS_USD))
    stt_rate_per_min = Decimal(str(settings.COST_PER_STT_MINUTE_USD))
    tts_rate_per_1k = Decimal(str(settings.COST_PER_1K_TTS_CHARS_USD))

    llm_cost = (Decimal(llm_tokens) / Decimal(1_000_000)) * llm_rate
    stt_cost = (Decimal(str(round(stt_seconds, 2))) / Decimal(60)) * stt_rate_per_min
    tts_cost = (Decimal(tts_chars) / Decimal(1_000)) * tts_rate_per_1k
    total = (llm_cost + stt_cost + tts_cost).quantize(Decimal("0.0001"))
    return max(Decimal("0.0000"), total)


async def _sync_usage_records_async(
    db: AsyncSession,
    redis: Redis | None = None,
    *,
    period_month: str | None = None,
) -> dict[str, Any]:
    """
    Roll up monthly call and AI usage metrics from PostgreSQL ``calls`` and
    Redis ``vocai:org:<org_id>:usage:<YYYY-MM>`` hashes into ``usage_records``.
    """
    target_month = period_month or utcnow().strftime("%Y-%m")
    start_dt, end_dt = _month_bounds(target_month)

    org_ids = list((await db.execute(select(Organization.id))).scalars().all())

    agg_stmt = (
        select(
            Call.organization_id,
            func.count(Call.id).label("total_calls"),
            func.coalesce(func.sum(Call.duration_sec), 0).label("total_duration_sec"),
            func.coalesce(func.sum(Call.groq_llm_tokens), 0).label("llm_tokens"),
            func.coalesce(func.sum(Call.groq_stt_seconds), 0.0).label("stt_seconds"),
            func.coalesce(func.sum(Call.groq_tts_chars), 0).label("tts_chars"),
            func.coalesce(
                func.sum(case((Call.tts_fallback_provider.is_not(None), 1), else_=0)),
                0,
            ).label("fallback_count"),
        )
        .where(
            Call.created_at >= start_dt,
            Call.created_at < end_dt,
            Call.status != CallStatus.QUEUED,
        )
        .group_by(Call.organization_id)
    )
    agg_rows = {row.organization_id: row for row in (await db.execute(agg_stmt)).all()}

    synced = 0
    for org_id in org_ids:
        db_row = agg_rows.get(org_id)
        db_calls = int(db_row.total_calls) if db_row else 0
        db_minutes = round(float(db_row.total_duration_sec) / 60.0, 2) if db_row else 0.0
        db_tokens = int(db_row.llm_tokens) if db_row else 0
        db_stt_sec = round(float(db_row.stt_seconds), 2) if db_row else 0.0
        db_tts_chars = int(db_row.tts_chars) if db_row else 0
        db_fallbacks = int(db_row.fallback_count) if db_row else 0

        r_calls = 0
        r_minutes = 0.0
        r_tokens = 0
        r_stt_sec = 0.0
        r_tts_chars = 0
        r_fallbacks = 0

        if redis is not None:
            try:
                raw_hash = await redis.hgetall(org_key(org_id, "usage", target_month))
                if raw_hash:
                    r_calls = int(raw_hash.get("total_calls", 0))
                    r_minutes = round(float(raw_hash.get("total_minutes", 0.0)), 2)
                    r_tokens = int(raw_hash.get("groq_llm_tokens", 0))
                    r_stt_sec = round(float(raw_hash.get("groq_stt_seconds", 0.0)), 2)
                    r_tts_chars = int(raw_hash.get("groq_tts_chars", 0))
                    r_fallbacks = int(raw_hash.get("tts_fallback_count", 0))
            except Exception:
                logger.warning("Failed to read Redis usage hash for org %s", org_id, exc_info=True)

        total_calls = max(db_calls, r_calls)
        total_minutes = max(db_minutes, r_minutes)
        llm_tokens = max(db_tokens, r_tokens)
        stt_seconds = max(db_stt_sec, r_stt_sec)
        tts_chars = max(db_tts_chars, r_tts_chars)
        fallback_count = max(db_fallbacks, r_fallbacks)

        if total_calls == 0 and llm_tokens == 0 and stt_seconds == 0.0 and tts_chars == 0:
            continue

        cost_usd = _estimate_cost_usd(
            llm_tokens=llm_tokens,
            stt_seconds=stt_seconds,
            tts_chars=tts_chars,
        )

        existing = (
            await db.execute(
                select(UsageRecord).where(
                    UsageRecord.organization_id == org_id,
                    UsageRecord.period_month == target_month,
                )
            )
        ).scalar_one_or_none()

        if existing is None:
            record = UsageRecord(
                id=new_id(),
                organization_id=org_id,
                period_month=target_month,
                total_calls=total_calls,
                total_minutes=total_minutes,
                groq_llm_tokens=llm_tokens,
                groq_stt_seconds=stt_seconds,
                groq_tts_chars=tts_chars,
                groq_cost_usd=cost_usd,
                tts_fallback_count=fallback_count,
            )
            db.add(record)
        else:
            existing.total_calls = total_calls
            existing.total_minutes = total_minutes
            existing.groq_llm_tokens = llm_tokens
            existing.groq_stt_seconds = stt_seconds
            existing.groq_tts_chars = tts_chars
            existing.groq_cost_usd = cost_usd
            existing.tts_fallback_count = fallback_count

        synced += 1

    await db.commit()
    return {"period_month": target_month, "synced_organizations": synced}


@celery_app.task(name="app.tasks.billing_tasks.sync_usage_records", queue="billing")
def sync_usage_records(period_month: str | None = None) -> dict[str, Any]:
    """Celery Beat task: sync monthly call & AI usage metrics into ``usage_records``."""

    async def _runner() -> dict[str, Any]:
        async with task_session() as db, task_redis() as r:
            return await _sync_usage_records_async(db, r, period_month=period_month)

    return run_async(_runner())


# ─────────────────────────────────────────────────────────────────────────────
# Step 4: Post-Call Persistence, Ledger, and Quota Reconciliation
# ─────────────────────────────────────────────────────────────────────────────

async def _settle_call_usage_async(
    db: AsyncSession,
    call_id: str,
    redis: Redis | None = None,
) -> dict[str, Any]:
    """
    Idempotent post-call persistence in PostgreSQL:
      1. One single DB transaction (atomicity guaranteed; rollbacks on failure).
      2. Checks MinuteLedger (call_id, entry_type) to prevent double billing.
      3. Reads authoritative final duration from Call.duration_sec (or Redis provider duration).
      4. Consumes current cycle plan minutes first.
      5. Consumes remaining duration from active MinuteGrant rows ordered by
         expires_at ASC (soonest expiry first; NULL expiry last) with SELECT ... FOR UPDATE.
      6. Updates MinuteGrant.seconds_used and sets status EXHAUSTED when full.
      7. Appends immutable MinuteLedger records (PLAN_USAGE / ADDON_USAGE) with balance snapshots.
      8. Updates Call duration, monthly UsageRecord rollup, and SubscriptionFeature.used_value.
    """
    now = utcnow()

    # 1. Load Call record with row-level lock to serialize concurrent settlements of the same call
    call = (
        await db.execute(
            select(Call).where(Call.id == call_id).with_for_update()
        )
    ).scalar_one_or_none()

    if call is None:
        logger.warning("_settle_call_usage_async: Call %s not found in DB", call_id)
        return {"settled": False, "reason": "call_not_found", "call_id": call_id}

    org_id = call.organization_id

    # 2. Idempotency check: has this call already been recorded in MinuteLedger?
    existing_ledger = (
        await db.execute(
            select(MinuteLedger.id).where(
                MinuteLedger.call_id == call_id,
                MinuteLedger.entry_type.in_([
                    MinuteLedgerEntryType.PLAN_USAGE,
                    MinuteLedgerEntryType.ADDON_USAGE,
                ]),
            ).limit(1)
        )
    ).scalar_one_or_none()

    if existing_ledger is not None:
        logger.info("_settle_call_usage_async: Call %s already settled in MinuteLedger (idempotent)", call_id)
        return {"settled": False, "reason": "already_settled", "call_id": call_id}

    # 3. Read authoritative duration (Redis settled duration takes precedence if present)
    billable_seconds = int(call.duration_sec or 0)
    if redis is not None:
        try:
            r_dur = await redis.get(f"org:{org_id}:settled_duration:{call_id}")
            if r_dur is not None:
                billable_seconds = max(billable_seconds, int(r_dur))
        except Exception:
            pass

    # Ensure call.duration_sec is set to authoritative billable seconds; end_reason is untouched
    call.duration_sec = billable_seconds

    # 4. Retrieve Subscription & Plan config
    sub = (
        await db.execute(
            select(Subscription)
            .options(joinedload(Subscription.plan))
            .where(Subscription.organization_id == org_id)
        )
    ).scalar_one_or_none()

    if sub and sub.plan:
        if sub.plan.max_minutes_per_month == -1:
            plan_total_s = -1  # Unlimited plan
        else:
            plan_total_s = int(sub.plan.max_minutes_per_month) * 60
    else:
        # Default Starter plan: 1,500 min = 90,000s
        plan_total_s = 90000

    period_start = sub.current_period_start if sub and sub.current_period_start else datetime(now.year, now.month, 1)

    # 5. Calculate used plan seconds in current billing cycle
    used_plan_stmt = select(
        func.coalesce(func.sum(func.abs(MinuteLedger.seconds_delta)), 0)
    ).where(
        MinuteLedger.organization_id == org_id,
        MinuteLedger.entry_type == MinuteLedgerEntryType.PLAN_USAGE,
        MinuteLedger.created_at >= period_start,
    )
    used_plan_s = int((await db.execute(used_plan_stmt)).scalar_one() or 0)

    if plan_total_s == -1:
        plan_remaining_s = 999999999
    else:
        plan_remaining_s = max(0, plan_total_s - used_plan_s)

    # 6. Split usage: Plan seconds first, then add-on grants
    plan_covered_s = min(billable_seconds, plan_remaining_s)
    addon_needed_s = billable_seconds - plan_covered_s

    # 7. Deduct from MinuteGrants (ordered by expires_at ASC, NULLs last; NOT FIFO by created_at)
    grant_deductions: list[tuple[MinuteGrant, int]] = []
    remaining_addon_to_deduct = addon_needed_s

    # Query all active, non-expired grants with SELECT ... FOR UPDATE row-locks
    grants_stmt = (
        select(MinuteGrant)
        .where(
            MinuteGrant.organization_id == org_id,
            MinuteGrant.status == MinuteGrantStatus.ACTIVE,
            or_(MinuteGrant.expires_at.is_(None), MinuteGrant.expires_at > now),
        )
        .order_by(MinuteGrant.expires_at.asc().nulls_last(), MinuteGrant.created_at.asc())
        .with_for_update()
    )
    active_grants = list((await db.execute(grants_stmt)).scalars().all())

    # Calculate initial total unspent seconds in active grants before deduction
    initial_total_grants = sum(max(0, g.seconds_granted - g.seconds_used) for g in active_grants)

    if addon_needed_s > 0:
        for grant in active_grants:
            if remaining_addon_to_deduct <= 0:
                break
            available_in_grant = max(0, grant.seconds_granted - grant.seconds_used)
            if available_in_grant <= 0:
                continue
            deduct = min(available_in_grant, remaining_addon_to_deduct)
            grant.seconds_used += deduct
            if grant.seconds_used >= grant.seconds_granted:
                grant.status = MinuteGrantStatus.EXHAUSTED
            grant_deductions.append((grant, deduct))
            remaining_addon_to_deduct -= deduct

    # 8. Compute running balance snapshots
    is_unlimited = (plan_total_s == -1)
    current_running_balance = (0 if (not is_unlimited and plan_remaining_s <= 0) else plan_remaining_s) + initial_total_grants

    # 9. Append MinuteLedger rows (one row per source)
    # Plan usage row:
    if plan_covered_s > 0 or (billable_seconds == 0 and not grant_deductions):
        if not is_unlimited:
            current_running_balance = max(0, current_running_balance - plan_covered_s)
        db.add(
            MinuteLedger(
                id=new_id(),
                organization_id=org_id,
                call_id=call.id,
                minute_grant_id=None,
                entry_type=MinuteLedgerEntryType.PLAN_USAGE,
                seconds_delta=-plan_covered_s,
                balance_after_seconds=-1 if is_unlimited else current_running_balance,
            )
        )

    # Add-on usage rows (per grant):
    for grant, deduct in grant_deductions:
        current_running_balance = max(0, current_running_balance - deduct)
        db.add(
            MinuteLedger(
                id=new_id(),
                organization_id=org_id,
                call_id=call.id,
                minute_grant_id=grant.id,
                entry_type=MinuteLedgerEntryType.ADDON_USAGE,
                seconds_delta=-deduct,
                balance_after_seconds=-1 if is_unlimited else current_running_balance,
            )
        )

    # If call consumed into grace overshoot beyond all plan and grants:
    if remaining_addon_to_deduct > 0:
        current_running_balance = 0
        db.add(
            MinuteLedger(
                id=new_id(),
                organization_id=org_id,
                call_id=call.id,
                minute_grant_id=None,
                entry_type=MinuteLedgerEntryType.ADDON_USAGE,
                seconds_delta=-remaining_addon_to_deduct,
                balance_after_seconds=0,
            )
        )

    # 10. Update monthly UsageRecord rollup
    target_month = now.strftime("%Y-%m")
    usage_rec = (
        await db.execute(
            select(UsageRecord).where(
                UsageRecord.organization_id == org_id,
                UsageRecord.period_month == target_month,
            )
        )
    ).scalar_one_or_none()
    duration_min = round(float(billable_seconds) / 60.0, 2)
    if usage_rec is None:
        usage_rec = UsageRecord(
            id=new_id(),
            organization_id=org_id,
            period_month=target_month,
            total_calls=1,
            total_minutes=duration_min,
        )
        db.add(usage_rec)
    else:
        usage_rec.total_calls = (usage_rec.total_calls or 0) + 1
        usage_rec.total_minutes = round(float(usage_rec.total_minutes or 0) + duration_min, 2)

    # 11. Update SubscriptionFeature.used_value if minutes feature exists
    if sub:
        feat = (
            await db.execute(
                select(SubscriptionFeature).where(
                    SubscriptionFeature.subscription_id == sub.id,
                    SubscriptionFeature.feature_key.in_(["minutes", "calling_minutes"]),
                )
            )
        ).scalar_one_or_none()
        if feat is not None:
            feat.used_value = (feat.used_value or 0) + math.ceil(billable_seconds / 60.0)

    # 12. Single atomic commit for all writes
    await db.commit()

    # 13. Check and dispatch 80%, 90%, 100% capacity threshold warnings
    try:
        from app.services.usage_notification_service import check_and_dispatch_usage_warnings
        await check_and_dispatch_usage_warnings(db=db, redis=redis, organization_id=org_id)
    except Exception as warn_exc:
        logger.warning("_settle_call_usage_async: Warning check error for org %s: %s", org_id, warn_exc)

    logger.info(
        "_settle_call_usage_async: Settled call %s for org %s (billable=%ds, plan=%ds, addon=%ds, balance_after=%ds)",
        call_id, org_id, billable_seconds, plan_covered_s, addon_needed_s, current_running_balance,
    )
    return {
        "settled": True,
        "call_id": call_id,
        "organization_id": org_id,
        "billable_seconds": billable_seconds,
        "plan_covered_seconds": plan_covered_s,
        "addon_seconds": addon_needed_s,
        "balance_after_seconds": current_running_balance,
    }


@celery_app.task(
    name="app.tasks.billing_tasks.settle_call_usage",
    bind=True,
    max_retries=5,
    default_retry_delay=5,
    queue="billing",
)
def settle_call_usage(self: Any, call_id: str) -> dict[str, Any]:
    """
    Celery task: Persist call minute usage to PostgreSQL (MinuteLedger, MinuteGrants, UsageRecords).
    Idempotent: safe to run multiple times. Retries up to 5 times with exponential backoff.
    """
    async def _runner() -> dict[str, Any]:
        async with task_session() as db, task_redis() as r:
            return await _settle_call_usage_async(db=db, call_id=call_id, redis=r)

    try:
        return run_async(_runner())
    except Exception as exc:
        retries = getattr(getattr(self, "request", None), "retries", 0)
        logger.error(
            "settle_call_usage failed for call %s (retry #%d): %s",
            call_id, retries, exc, exc_info=True,
        )
        if hasattr(self, "retry") and callable(self.retry):
            raise self.retry(exc=exc, countdown=5 * (2 ** retries))
        raise exc


async def _reconcile_quota_async(
    db: AsyncSession,
    redis: Redis,
) -> dict[str, Any]:
    """
    Celery Beat task (every 5 minutes):
    For orgs active in the last 24h, compares Redis used_s/limit_s with PostgreSQL totals.
    If discrepancy > 30s:
      - Logs warning with both numbers.
      - Never repairs while the org has live leases unless the difference exceeds 5 minutes (300s).
      - Rebuilds Redis from PostgreSQL (rebuild_from_db).
    """
    now = utcnow()
    since_24h = now - timedelta(hours=24)

    # 1. Orgs active in the last 24h (calls or grants)
    call_orgs = select(Call.organization_id).where(Call.created_at >= since_24h).distinct()
    grant_orgs = select(MinuteGrant.organization_id).where(MinuteGrant.created_at >= since_24h).distinct()
    active_org_ids = list(
        (
            await db.execute(call_orgs.union(grant_orgs))
        ).scalars().all()
    )

    quota_service = QuotaMeterService(redis)
    repaired: list[str] = []
    skipped_live: list[str] = []

    for org_id in active_org_ids:
        r_used_raw = await redis.get(quota_service.key_used(org_id))
        r_limit_raw = await redis.get(quota_service.key_limit(org_id))

        if r_used_raw is None or r_limit_raw is None:
            # Cold start: rebuild from DB immediately
            await quota_service.rebuild_from_db(org_id, db)
            repaired.append(org_id)
            continue

        r_used = int(r_used_raw)
        r_limit = int(r_limit_raw)

        # Compute PostgreSQL state
        sub = (
            await db.execute(
                select(Subscription)
                .options(joinedload(Subscription.plan))
                .where(Subscription.organization_id == org_id)
            )
        ).scalar_one_or_none()

        period_start = sub.current_period_start if sub and sub.current_period_start else datetime(now.year, now.month, 1)
        plan_limit_s = (int(sub.plan.max_minutes_per_month) * 60) if sub and sub.plan and sub.plan.max_minutes_per_month != -1 else (-1 if sub and sub.plan else 90000)

        grants_res = await db.execute(
            select(MinuteGrant).where(
                MinuteGrant.organization_id == org_id,
                MinuteGrant.status == MinuteGrantStatus.ACTIVE,
                or_(MinuteGrant.expires_at.is_(None), MinuteGrant.expires_at > now),
            )
        )
        active_grant_s = sum(max(0, g.seconds_granted - g.seconds_used) for g in grants_res.scalars().all())
        db_limit = -1 if plan_limit_s == -1 else (plan_limit_s + active_grant_s)

        calls_res = await db.execute(
            select(func.coalesce(func.sum(Call.duration_sec), 0)).where(
                Call.organization_id == org_id,
                Call.created_at >= period_start,
                Call.status != CallStatus.QUEUED,
            )
        )
        db_used = int(calls_res.scalar_one() or 0)

        used_diff = abs(r_used - db_used)
        limit_diff = 0 if db_limit == -1 and r_limit == -1 else abs(r_limit - db_limit)
        max_diff = max(used_diff, limit_diff)

        if max_diff > 30:
            logger.warning(
                "reconcile_quota: Quota drift detected for org %s: Redis (used=%ds, limit=%ds) vs PostgreSQL (used=%ds, limit=%ds), diff=%ds",
                org_id, r_used, r_limit, db_used, db_limit, max_diff,
            )

            # Check if org has active leases in Redis
            active_leases = await redis.hgetall(quota_service.key_active_leases(org_id))
            # ARCHITECTURAL DECISION:
            # We never repair Redis from PostgreSQL while the org has live leases, unless the
            # discrepancy exceeds 5 minutes (300 seconds).
            # Why? Live calls hold temporary reservations in `reserved_s`, and their duration has not yet
            # settled into `used_s`. Overwriting Redis with PostgreSQL totals while a call is live would
            # wipe out active reservations and cause race conditions or premature cutoffs.
            # However, if the drift exceeds 300 seconds, it indicates catastrophic desynchronization or
            # leaked state, justifying an emergency forced rebuild.
            if active_leases and max_diff <= 300:
                logger.info(
                    "reconcile_quota: Skipping repair for org %s because %d active leases exist and drift (%ds) <= 300s",
                    org_id, len(active_leases), max_diff,
                )
                skipped_live.append(org_id)
            else:
                await quota_service.rebuild_from_db(org_id, db)
                repaired.append(org_id)
                logger.info("reconcile_quota: Successfully repaired Redis quota for org %s", org_id)

    return {"active_orgs_checked": len(active_org_ids), "repaired": repaired, "skipped_live": skipped_live}


@celery_app.task(name="app.tasks.billing_tasks.reconcile_quota", queue="billing")
def reconcile_quota() -> dict[str, Any]:
    """Celery Beat task (every 5 min): Reconcile Redis quota against PostgreSQL source of truth."""

    async def _runner() -> dict[str, Any]:
        async with task_session() as db, task_redis() as r:
            return await _reconcile_quota_async(db=db, redis=r)

    return run_async(_runner())


async def _reconcile_expired_leases_all_async(redis: Redis) -> dict[str, Any]:
    """
    Celery Beat task (every 2 minutes):
    Scans Redis for org:*:active_leases and reclaims any leases whose call TTL expired.
    """
    quota_service = QuotaMeterService(redis)
    reclaimed_total = 0
    orgs_reconciled = 0

    async for key in redis.scan_iter("org:*:active_leases"):
        # key format: org:{org_id}:active_leases
        key_str = key.decode("utf-8") if isinstance(key, bytes) else str(key)
        parts = key_str.split(":")
        if len(parts) >= 2:
            org_id = parts[1]
            reclaimed = await quota_service.reconcile_expired_leases(org_id)
            if reclaimed > 0:
                reclaimed_total += reclaimed
            orgs_reconciled += 1

    logger.info("reconcile_expired_leases_all: Checked %d orgs, reclaimed %d seconds", orgs_reconciled, reclaimed_total)
    return {"orgs_checked": orgs_reconciled, "seconds_reclaimed": reclaimed_total}


@celery_app.task(name="app.tasks.billing_tasks.reconcile_expired_leases_all", queue="billing")
def reconcile_expired_leases_all() -> dict[str, Any]:
    """Celery Beat task (every 2 min): Reclaim expired call leases across all active organizations."""

    async def _runner() -> dict[str, Any]:
        async with task_redis() as r:
            return await _reconcile_expired_leases_all_async(redis=r)

    return run_async(_runner())


async def _expire_minute_grants_async(
    db: AsyncSession,
    redis: Redis,
) -> dict[str, Any]:
    """
    Celery Beat task (hourly):
    Finds expired active MinuteGrants, marks them EXPIRED, appends EXPIRY MinuteLedger rows,
    and decrements the org's Redis limit_s by the unspent amount.
    """
    now = utcnow()
    quota_service = QuotaMeterService(redis)

    expired_grants = list(
        (
            await db.execute(
                select(MinuteGrant).where(
                    MinuteGrant.status == MinuteGrantStatus.ACTIVE,
                    MinuteGrant.expires_at.is_not(None),
                    MinuteGrant.expires_at <= now,
                )
            )
        ).scalars().all()
    )

    expired_count = 0
    total_unspent_expired = 0

    for grant in expired_grants:
        unspent_s = max(0, grant.seconds_granted - grant.seconds_used)
        grant.status = MinuteGrantStatus.EXPIRED

        if unspent_s > 0:
            # Atomically lower the org's Redis limit
            await quota_service.decrease_limit(grant.organization_id, unspent_s)

            # Read current remaining available in Redis for ledger snapshot
            current_avail = await quota_service.available(grant.organization_id)

            # Append immutable EXPIRY ledger row
            db.add(
                MinuteLedger(
                    id=new_id(),
                    organization_id=grant.organization_id,
                    call_id=None,
                    minute_grant_id=grant.id,
                    entry_type=MinuteLedgerEntryType.EXPIRY,
                    seconds_delta=-unspent_s,
                    balance_after_seconds=max(0, current_avail),
                )
            )
            total_unspent_expired += unspent_s

        expired_count += 1

    await db.commit()
    logger.info("expire_minute_grants: Expired %d grants, deducted %d unspent seconds", expired_count, total_unspent_expired)
    return {"expired_grants": expired_count, "seconds_deducted": total_unspent_expired}


@celery_app.task(name="app.tasks.billing_tasks.expire_minute_grants", queue="billing")
def expire_minute_grants() -> dict[str, Any]:
    """Celery Beat task (hourly): Expire unspent add-on minute grants and lower Redis quota limits."""

    async def _runner() -> dict[str, Any]:
        async with task_session() as db, task_redis() as r:
            return await _expire_minute_grants_async(db=db, redis=r)

    return run_async(_runner())


async def _sync_billing_cycle_limits_async(
    db: AsyncSession,
    redis: Redis,
    org_id: str | None = None,
) -> dict[str, Any]:
    """
    Synchronizes Redis quota limits for an organization (or all organizations) entering a new billing cycle:
      - Resets used_s = 0 in Redis.
      - Recomputes limit_s from the new cycle (monthly plan seconds + still-valid active MinuteGrants).

    HOW BILLING CYCLE START IS DETERMINED:
    Each Subscription entity tracks `current_period_start` and `current_period_end`.
    When `utcnow() >= subscription.current_period_end`, the previous monthly cycle has elapsed.
    During cycle renewal, `current_period_start` advances to now and `current_period_end` to the next period.
    This task is invoked during cycle transition to wipe the cycle's `used_s` counter in Redis back to 0
    while rolling over unexpired add-on MinuteGrants.
    """
    now = utcnow()
    quota_service = QuotaMeterService(redis)

    query = select(Subscription).options(joinedload(Subscription.plan))
    if org_id:
        query = query.where(Subscription.organization_id == org_id)

    subscriptions = list((await db.execute(query)).scalars().all())
    synced_orgs: list[str] = []

    for sub in subscriptions:
        oid = sub.organization_id
        # Reset Redis cycle used counter to 0
        await redis.set(quota_service.key_used(oid), 0)

        # Compute new cycle total limit
        plan_limit_s = (int(sub.plan.max_minutes_per_month) * 60) if sub.plan and sub.plan.max_minutes_per_month != -1 else (-1 if sub.plan else 90000)

        grants_res = await db.execute(
            select(MinuteGrant).where(
                MinuteGrant.organization_id == oid,
                MinuteGrant.status == MinuteGrantStatus.ACTIVE,
                or_(MinuteGrant.expires_at.is_(None), MinuteGrant.expires_at > now),
            )
        )
        active_grant_s = sum(max(0, g.seconds_granted - g.seconds_used) for g in grants_res.scalars().all())
        total_limit_s = -1 if plan_limit_s == -1 else (plan_limit_s + active_grant_s)

        await redis.set(quota_service.key_limit(oid), total_limit_s)
        synced_orgs.append(oid)
        logger.info("sync_billing_cycle_limits: Reset used_s=0 and limit_s=%d for org %s", total_limit_s, oid)

        # Step 7: Trigger on_minutes_credited hook for new billing cycle
        try:
            from app.services.minute_credit_hooks import on_minutes_credited
            await on_minutes_credited(oid, db=db, redis=redis)
        except Exception as hook_err:
            logger.warning("sync_billing_cycle_limits: on_minutes_credited error for org %s: %s", oid, hook_err)

    return {"synced_orgs": synced_orgs}


@celery_app.task(name="app.tasks.billing_tasks.sync_billing_cycle_limits", queue="billing")
def sync_billing_cycle_limits(org_id: str | None = None) -> dict[str, Any]:
    """Celery task: Reset Redis used counter and refresh limits for new billing cycle."""

    async def _runner() -> dict[str, Any]:
        async with task_session() as db, task_redis() as r:
            return await _sync_billing_cycle_limits_async(db=db, redis=r, org_id=org_id)

    return run_async(_runner())


async def _reconcile_minute_pack_payments_async(
    db: AsyncSession,
    redis: Redis,
    gateway: PaymentGateway | None = None,
    transaction_id: str | None = None,
    organization_id: str | None = None,
) -> dict[str, Any]:
    """
    Celery Beat task (every 15 min):
    Scans CREATED transactions older than 30 minutes:
    - If unpaid after 24 hours, marks FAILED.
    - Otherwise queries Razorpay for order status. If paid, executes credit_paid_transaction().
    """
    now = utcnow()
    older_than_30m = now - timedelta(minutes=30)
    older_than_24h = now - timedelta(hours=24)

    gw = gateway or get_payment_gateway()

    stmt = (
        select(MinutePackTransaction)
        .where(
            MinutePackTransaction.status == MinutePackTransactionStatus.CREATED,
            MinutePackTransaction.created_at <= older_than_30m,
        )
    )
    if transaction_id:
        stmt = stmt.where(MinutePackTransaction.id == transaction_id)
    if organization_id:
        stmt = stmt.where(MinutePackTransaction.organization_id == organization_id)

    stmt = stmt.order_by(MinutePackTransaction.created_at.asc())
    pending_txs = list((await db.execute(stmt)).scalars().all())

    credited: list[str] = []
    expired: list[str] = []

    for tx in pending_txs:
        # 1. If older than 24h and still unpaid -> mark FAILED
        if tx.created_at <= older_than_24h:
            tx.status = MinutePackTransactionStatus.FAILED
            tx.failure_reason = "Payment window expired (unpaid after 24 hours)"
            await db.commit()
            expired.append(tx.id)
            logger.info("reconcile_minute_pack_payments: Marked expired transaction %s as FAILED", tx.id)
            continue

        # 2. Query Razorpay order if provider_order_id exists
        if not tx.provider_order_id:
            continue

        try:
            order_data = await gw.fetch_order(tx.provider_order_id)
        except Exception as exc:
            logger.warning(
                "reconcile_minute_pack_payments: Gateway fetch failed for order %s: %s",
                tx.provider_order_id,
                exc,
            )
            continue

        if order_data.get("status") == "paid":
            # Fetch payments list to extract payment ID
            payment_id = None
            try:
                payments_data = await gw.fetch_order_payments(tx.provider_order_id)
                items = payments_data.get("items", [])
                if items:
                    payment_id = items[0].get("id")
            except Exception as pay_exc:
                logger.debug("reconcile_minute_pack_payments: Could not fetch payments list: %s", pay_exc)

            if not payment_id:
                payment_id = f"pay_rec_{tx.id}"

            try:
                success = await credit_paid_transaction(
                    db=db,
                    transaction=tx,
                    payment_id=payment_id,
                    raw_payload=order_data,
                    redis=redis,
                )
                if success:
                    credited.append(tx.id)
                    logger.info(
                        "reconcile_minute_pack_payments: Successfully credited paid-but-missed-webhook tx %s",
                        tx.id,
                    )
            except Exception as cred_exc:
                await db.rollback()
                logger.error("reconcile_minute_pack_payments: Failed to credit tx %s: %s", tx.id, cred_exc)

    return {"credited_count": len(credited), "credited_ids": credited, "expired_count": len(expired), "expired_ids": expired}


@celery_app.task(name="app.tasks.billing_tasks.reconcile_minute_pack_payments", queue="billing")
def reconcile_minute_pack_payments(
    transaction_id: str | None = None,
    organization_id: str | None = None,
) -> dict[str, Any]:
    """Celery task: Reconcile pending minute pack checkout transactions against Razorpay."""

    async def _runner() -> dict[str, Any]:
        async with task_session() as db, task_redis() as r:
            return await _reconcile_minute_pack_payments_async(
                db=db,
                redis=r,
                transaction_id=transaction_id,
                organization_id=organization_id,
            )

    return run_async(_runner())

