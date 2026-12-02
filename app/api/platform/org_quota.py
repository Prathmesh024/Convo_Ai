"""Super Admin organization quota inspection endpoint (/platform/orgs/{org_id}/quota).

What this file does / Why it lives here:
Provides customer support and super administrators with an instant single-call
diagnostic view comparing live Redis quota counters against authoritative
PostgreSQL ledgers, calculating any drift.
"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.api.deps import DbSession, RedisClient, require_super_admin
from app.core.exceptions import NotFoundError
from app.core.time import utcnow
from app.models.organization import Organization
from app.models.platform_user import PlatformUser
from app.schemas.common import APIModel
from app.services.quota_meter_service import QuotaMeterService
from app.services.usage_notification_service import calculate_org_capacity_and_usage

router = APIRouter(
    tags=["Organizations Quota (Super Admin)"],
    dependencies=[Depends(require_super_admin)],
)

SuperAdmin = Annotated[PlatformUser, Depends(require_super_admin)]


class RedisQuotaDetail(APIModel):
    limit_s: int
    used_s: int
    reserved_s: int
    available_s: int


class PostgresQuotaDetail(APIModel):
    plan_limit_s: int
    active_grants_s: int
    total_limit_s: int
    settled_plan_usage_s: int
    settled_addon_usage_s: int
    total_used_s: int
    active_grants_remaining_s: int
    balance_remaining_s: int


class QuotaDriftDetail(APIModel):
    limit_drift_s: int
    used_drift_s: int
    has_drift: bool


class OrgQuotaDiagnosticResponse(APIModel):
    organization_id: str
    redis: RedisQuotaDetail
    postgres: PostgresQuotaDetail
    drift: QuotaDriftDetail


@router.get(
    "/orgs/{org_id}/quota",
    response_model=OrgQuotaDiagnosticResponse,
    summary="Inspect live Redis vs PostgreSQL quota and drift for an organization (Super Admin)",
)
async def get_org_quota_diagnostic(
    org_id: str,
    db: DbSession,
    redis: RedisClient,
    admin: SuperAdmin,
) -> OrgQuotaDiagnosticResponse:
    """
    Diagnostic endpoint comparing Redis live counters next to authoritative PostgreSQL ledgers.
    Allows support engineers to identify cache desync or drift in one call.
    """
    # 1. Verify organization exists
    org = (await db.execute(select(Organization).where(Organization.id == org_id))).scalar_one_or_none()
    if org is None:
        raise NotFoundError(f"Organization '{org_id}' not found", code="ORG_NOT_FOUND")

    now = utcnow()

    # 2. Read live Redis counters
    r_limit_raw = await redis.get(QuotaMeterService.key_limit(org_id))
    r_used_raw = await redis.get(QuotaMeterService.key_used(org_id))
    r_reserved_raw = await redis.get(QuotaMeterService.key_reserved(org_id))

    r_limit_s = int(r_limit_raw or 0)
    r_used_s = int(r_used_raw or 0)
    r_reserved_s = int(r_reserved_raw or 0)

    meter = QuotaMeterService(redis)
    r_available_s = await meter.available(org_id)

    # 3. Read authoritative PostgreSQL numbers
    stats = await calculate_org_capacity_and_usage(db, org_id, now)

    pg_plan_limit = stats["plan_total_s"]
    pg_addon_limit = stats["addon_total_s"]
    pg_total_limit = stats["total_capacity_s"]

    pg_plan_used = stats["plan_used_s"]
    pg_addon_used = stats["addon_used_s"]
    pg_total_used = stats["total_used_s"]

    pg_addon_remaining = stats["addon_remaining_s"]
    pg_balance_remaining = stats["total_remaining_s"]

    # 4. Calculate drift
    limit_drift = r_limit_s - pg_total_limit
    used_drift = r_used_s - pg_total_used
    has_drift = (limit_drift != 0) or (used_drift != 0)

    return OrgQuotaDiagnosticResponse(
        organization_id=org_id,
        redis=RedisQuotaDetail(
            limit_s=r_limit_s,
            used_s=r_used_s,
            reserved_s=r_reserved_s,
            available_s=r_available_s,
        ),
        postgres=PostgresQuotaDetail(
            plan_limit_s=pg_plan_limit,
            active_grants_s=pg_addon_limit,
            total_limit_s=pg_total_limit,
            settled_plan_usage_s=pg_plan_used,
            settled_addon_usage_s=pg_addon_used,
            total_used_s=pg_total_used,
            active_grants_remaining_s=pg_addon_remaining,
            balance_remaining_s=pg_balance_remaining,
        ),
        drift=QuotaDriftDetail(
            limit_drift_s=limit_drift,
            used_drift_s=used_drift,
            has_drift=has_drift,
        ),
    )
