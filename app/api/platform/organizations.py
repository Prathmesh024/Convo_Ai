"""Super Admin organization management endpoints (/api/platform/organizations)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import selectinload

from app.api.deps import DbSession, client_ip, require_super_admin
from app.core.exceptions import ConflictError, NotFoundError
from app.models import Organization, Plan, PlatformUser, Subscription, UsageRecord
from app.models.enums import OrganizationStatus, SubscriptionStatus
from app.schemas.platform import (
    OrganizationDetail,
    OrganizationListItem,
    OrganizationSuspendRequest,
    PlatformPage,
    SubscriptionSummary,
    UsageSummary,
)
from app.services.audit_service import add_platform_audit

router = APIRouter(
    prefix="/organizations",
    tags=["Organizations (Super Admin)"],
    dependencies=[Depends(require_super_admin)],
)

SuperAdmin = Annotated[PlatformUser, Depends(require_super_admin)]


# ── Helpers ──────────────────────────────────────────────────────────────────


async def _build_org_detail(db: DbSession, org: Organization) -> OrganizationDetail:
    """Build full detail response with eager-loaded subscription and latest usage record."""
    sub = org.subscription
    sub_summary: SubscriptionSummary | None = None
    if sub is not None:
        sub_summary = SubscriptionSummary(
            id=sub.id,
            plan_id=sub.plan_id,
            plan_name=sub.plan.name if sub.plan else None,
            status=sub.status,
            billing_cycle=sub.billing_cycle,
            current_period_start=sub.current_period_start,
            current_period_end=sub.current_period_end,
            payment_gateway=sub.payment_gateway,
            admin_notes=sub.admin_notes,
        )

    usage_stmt = (
        select(UsageRecord)
        .where(UsageRecord.organization_id == org.id)
        .order_by(UsageRecord.period_month.desc())
        .limit(1)
    )
    usage = (await db.execute(usage_stmt)).scalar_one_or_none()
    usage_summary: UsageSummary | None = None
    if usage is not None:
        usage_summary = UsageSummary(
            period_month=usage.period_month,
            total_calls=usage.total_calls,
            total_minutes=usage.total_minutes,
            groq_llm_tokens=usage.groq_llm_tokens,
            groq_stt_seconds=usage.groq_stt_seconds,
            groq_tts_chars=usage.groq_tts_chars,
            groq_cost_usd=usage.groq_cost_usd,
        )

    return OrganizationDetail(
        id=org.id,
        name=org.name,
        slug=org.slug,
        logo_url=org.logo_url,
        timezone=org.timezone,
        status=org.status,
        created_at=org.created_at,
        updated_at=org.updated_at,
        subscription=sub_summary,
        usage_summary=usage_summary,
    )


# ── Endpoints ────────────────────────────────────────────────────────────────


@router.get(
    "",
    response_model=PlatformPage[OrganizationListItem],
    summary="List organizations (paginated)",
)
async def list_organizations(
    db: DbSession,
    status: OrganizationStatus | None = None,
    plan: str | None = None,
    search: str | None = None,
    limit: int = Query(default=20, ge=1, le=100, description="Items to return"),
    offset: int = Query(default=0, ge=0, description="Items to skip"),
) -> PlatformPage[OrganizationListItem]:
    """List organizations with limit/offset pagination and filters for status, plan, and name/slug."""
    filters = []

    if status is not None:
        filters.append(Organization.status == status)

    if plan is not None and plan.strip():
        p_term = plan.strip()
        filters.append(
            Organization.subscription.has(
                Subscription.plan.has(
                    or_(
                        Plan.name.ilike(p_term),
                        Plan.id == p_term,
                    )
                )
            )
        )

    if search is not None and search.strip():
        s_term = f"%{search.strip()}%"
        filters.append(
            or_(
                Organization.name.ilike(s_term),
                Organization.slug.ilike(s_term),
            )
        )

    # Count total matching rows
    count_stmt = select(func.count(Organization.id))
    if filters:
        count_stmt = count_stmt.where(and_(*filters))
    total = (await db.execute(count_stmt)).scalar() or 0

    # Fetch page
    stmt = (
        select(Organization)
        .options(selectinload(Organization.subscription).selectinload(Subscription.plan))
        .order_by(Organization.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    if filters:
        stmt = stmt.where(and_(*filters))

    rows = (await db.execute(stmt)).scalars().all()

    items = [
        OrganizationListItem(
            id=org.id,
            name=org.name,
            slug=org.slug,
            logo_url=org.logo_url,
            timezone=org.timezone,
            status=org.status,
            created_at=org.created_at,
            plan_id=org.subscription.plan_id if org.subscription else None,
            plan_name=org.subscription.plan.name if (org.subscription and org.subscription.plan) else None,
            subscription_status=org.subscription.status if org.subscription else None,
        )
        for org in rows
    ]

    return PlatformPage[OrganizationListItem](
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{id}",
    response_model=OrganizationDetail,
    summary="Get organization details",
)
async def get_organization(
    id: str,
    db: DbSession,
) -> OrganizationDetail:
    """Get full details of an organization, including subscription and latest usage."""
    stmt = (
        select(Organization)
        .options(selectinload(Organization.subscription).selectinload(Subscription.plan))
        .where(Organization.id == id)
    )
    org = (await db.execute(stmt)).scalar_one_or_none()
    if org is None:
        raise NotFoundError(f"Organization '{id}' not found", code="ORGANIZATION_NOT_FOUND")

    return await _build_org_detail(db, org)


@router.patch(
    "/{id}/suspend",
    response_model=OrganizationDetail,
    summary="Suspend an organization",
)
async def suspend_organization(
    id: str,
    payload: OrganizationSuspendRequest,
    request: Request,
    db: DbSession,
    admin: SuperAdmin,
) -> OrganizationDetail:
    """Suspend an organization only from ACTIVE or TRIAL status. Stores previous status in audit."""
    stmt = (
        select(Organization)
        .options(selectinload(Organization.subscription).selectinload(Subscription.plan))
        .where(Organization.id == id)
    )
    org = (await db.execute(stmt)).scalar_one_or_none()
    if org is None:
        raise NotFoundError(f"Organization '{id}' not found", code="ORGANIZATION_NOT_FOUND")

    if org.status == OrganizationStatus.SUSPENDED:
        raise ConflictError(
            f"Organization '{id}' is already suspended",
            code="ORGANIZATION_ALREADY_SUSPENDED",
        )

    if org.status not in (OrganizationStatus.ACTIVE, OrganizationStatus.TRIAL):
        raise ConflictError(
            f"Cannot suspend organization with status '{org.status.value}'. Must be ACTIVE or TRIAL.",
            code="INVALID_STATUS_TRANSITION",
        )

    prev_status = org.status
    org.status = OrganizationStatus.SUSPENDED

    add_platform_audit(
        db,
        platform_user_id=admin.id,
        action="organization.suspend",
        target_org_id=org.id,
        details={"reason": payload.reason, "previous_status": prev_status.value},
        ip_address=client_ip(request),
    )
    await db.commit()
    await db.refresh(org)

    return await _build_org_detail(db, org)


@router.patch(
    "/{id}/activate",
    response_model=OrganizationDetail,
    summary="Activate an organization",
)
async def activate_organization(
    id: str,
    request: Request,
    db: DbSession,
    admin: SuperAdmin,
) -> OrganizationDetail:
    """Activate an organization only from SUSPENDED. Restores to TRIAL if subscription is TRIAL, else ACTIVE."""
    stmt = (
        select(Organization)
        .options(selectinload(Organization.subscription).selectinload(Subscription.plan))
        .where(Organization.id == id)
    )
    org = (await db.execute(stmt)).scalar_one_or_none()
    if org is None:
        raise NotFoundError(f"Organization '{id}' not found", code="ORGANIZATION_NOT_FOUND")

    if org.status != OrganizationStatus.SUSPENDED:
        if org.status == OrganizationStatus.ACTIVE:
            raise ConflictError(
                f"Organization '{id}' is already active",
                code="ORGANIZATION_ALREADY_ACTIVE",
            )
        raise ConflictError(
            f"Only suspended organizations can be activated (current status: '{org.status.value}')",
            code="INVALID_STATUS_TRANSITION",
        )

    prev_status = org.status

    # Restore to TRIAL if org's subscription.status is TRIAL, else ACTIVE
    restored_status = (
        OrganizationStatus.TRIAL
        if org.subscription and org.subscription.status == SubscriptionStatus.TRIAL
        else OrganizationStatus.ACTIVE
    )
    org.status = restored_status

    add_platform_audit(
        db,
        platform_user_id=admin.id,
        action="organization.activate",
        target_org_id=org.id,
        details={"previous_status": prev_status.value, "restored_status": restored_status.value},
        ip_address=client_ip(request),
    )
    await db.commit()
    await db.refresh(org)

    return await _build_org_detail(db, org)
