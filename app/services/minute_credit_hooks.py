"""Minute credit event hooks for reactive billing operations.

What this file does / Why it lives here:
This module defines life-cycle hooks triggered immediately after calling minutes are
successfully credited to an organization (add-on pack purchase, subscription plan upgrade,
or new billing cycle reset).

Step 7:
1. Queries campaigns with status PAUSED_QUOTA for the organization.
2. Checks if live available quota is at or above the org's average call duration (default 180s).
3. Resumes them to RUNNING (never touching manually PAUSED, CANCELLED, or COMPLETED campaigns).
4. Re-enqueues dispatch via tick_active_campaigns.delay().
5. Clears quota warning markers (80%, 90%, 100%) if usage fell below thresholds.
"""

from __future__ import annotations

import logging
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time import utcnow
from app.database import AsyncSessionLocal
from app.models.campaign import Campaign
from app.models.enums import CampaignStatus
from app.redis_client import redis as default_redis
from app.services.quota_meter_service import QuotaMeterService
from app.services.usage_notification_service import clear_usage_warning_markers

logger = logging.getLogger(__name__)


async def on_minutes_credited(
    organization_id: str,
    db: AsyncSession | None = None,
    redis: Redis | None = None,
) -> dict[str, Any]:
    """
    Hook invoked when an organization receives calling minute credits.

    Resumes ONLY campaigns in PAUSED_QUOTA state if available quota meets
    or exceeds the organization's average call duration threshold.
    Re-enqueues dispatch via tick_active_campaigns.
    """
    logger.info("on_minutes_credited hook executing for organization %s", organization_id)

    if db is not None and redis is not None:
        return await _on_minutes_credited_core(organization_id, db, redis)

    session_factory = AsyncSessionLocal
    r_client = redis or default_redis

    if db is not None:
        return await _on_minutes_credited_core(organization_id, db, r_client)

    async with session_factory() as session:
        return await _on_minutes_credited_core(organization_id, session, r_client)


async def _on_minutes_credited_core(
    organization_id: str,
    db: AsyncSession,
    redis: Redis,
) -> dict[str, Any]:
    # 1. Clear warning markers if new capacity dropped percent_used below 80/90/100%
    try:
        await clear_usage_warning_markers(db=db, redis=redis, organization_id=organization_id)
    except Exception as clr_err:
        logger.warning("on_minutes_credited: Error clearing warning markers: %s", clr_err)

    # 2. Query campaigns for this organization in PAUSED_QUOTA state
    stmt = (
        select(Campaign)
        .where(
            Campaign.organization_id == organization_id,
            Campaign.status == CampaignStatus.PAUSED_QUOTA,
        )
    )
    paused_campaigns = list((await db.execute(stmt)).scalars().all())

    if not paused_campaigns:
        logger.debug("on_minutes_credited: No PAUSED_QUOTA campaigns found for org %s", organization_id)
        return {"resumed_count": 0, "resumed_campaign_ids": []}

    # 3. Read live available quota from Redis
    from app.tasks.campaign_tasks import get_org_average_call_duration_s

    avg_call_s = await get_org_average_call_duration_s(db, organization_id, default_s=180)
    meter = QuotaMeterService(redis)
    avail_s = await meter.available(organization_id)

    if avail_s < avg_call_s:
        logger.info(
            "on_minutes_credited: Quota still below threshold for org %s (%ds < %ds); campaigns remain PAUSED_QUOTA",
            organization_id, avail_s, avg_call_s,
        )
        return {
            "resumed_count": 0,
            "resumed_campaign_ids": [],
            "reason": "insufficient_quota",
            "available_seconds": avail_s,
            "required_seconds": avg_call_s,
        }

    # 4. Resume ONLY the PAUSED_QUOTA campaigns (never touching manual PAUSED)
    now = utcnow()
    resumed_ids: list[str] = []
    for c in paused_campaigns:
        c.status = CampaignStatus.RUNNING
        c.pause_reason = None
        c.updated_at = now
        resumed_ids.append(c.id)

    await db.commit()
    logger.info(
        "on_minutes_credited: Resumed %d PAUSED_QUOTA campaigns for org %s (ids=%s)",
        len(resumed_ids), organization_id, resumed_ids,
    )

    # 5. Re-enqueue dispatch through existing dispatch mechanism
    try:
        from app.tasks.campaign_tasks import tick_active_campaigns
        tick_active_campaigns.delay()
    except Exception as celery_err:
        logger.warning("on_minutes_credited: Failed to trigger tick_active_campaigns.delay(): %s", celery_err)

    return {"resumed_count": len(resumed_ids), "resumed_campaign_ids": resumed_ids}
