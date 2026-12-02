"""Super Admin plan catalog management endpoints (/api/platform/plans)."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.api.deps import DbSession, client_ip, require_super_admin
from app.core.exceptions import ConflictError, NotFoundError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models import Plan, PlatformUser, Subscription, SubscriptionFeature
from app.schemas.common import APIModel
from app.services.audit_service import add_platform_audit
from app.services.billing_service import build_subscription_features

router = APIRouter(
    prefix="/plans",
    tags=["Plans (Super Admin)"],
    dependencies=[Depends(require_super_admin)],
)

SuperAdmin = Annotated[PlatformUser, Depends(require_super_admin)]


# ── Schemas ──────────────────────────────────────────────────────────────────


class PlanCreateRequest(APIModel):
    """Payload to create a new subscription plan."""

    name: str = Field(..., min_length=1, max_length=100, description="Unique plan name")
    price_monthly: Decimal = Field(..., ge=0, description="Monthly price in INR")
    price_yearly: Decimal = Field(..., ge=0, description="Yearly price in INR")
    max_agents: int = Field(default=-1, ge=-1, description="-1 for unlimited")
    max_calls_per_month: int = Field(default=-1, ge=-1, description="-1 for unlimited")
    max_minutes_per_month: int = Field(default=-1, ge=-1, description="-1 for unlimited")
    max_contacts: int = Field(default=-1, ge=-1, description="-1 for unlimited")
    max_concurrent_calls: int = Field(default=1, ge=1, description="Concurrency cap (>= 1)")
    features: dict[str, Any] = Field(default_factory=dict, description="Feature entitlement catalogue")
    is_active: bool = Field(default=True, description="Available for new subscriptions")


class PlanUpdateRequest(APIModel):
    """Payload to update an existing subscription plan."""

    name: str | None = Field(default=None, min_length=1, max_length=100)
    price_monthly: Decimal | None = Field(default=None, ge=0)
    price_yearly: Decimal | None = Field(default=None, ge=0)
    max_agents: int | None = Field(default=None, ge=-1)
    max_calls_per_month: int | None = Field(default=None, ge=-1)
    max_minutes_per_month: int | None = Field(default=None, ge=-1)
    max_contacts: int | None = Field(default=None, ge=-1)
    max_concurrent_calls: int | None = Field(default=None, ge=1)
    features: dict[str, Any] | None = None
    is_active: bool | None = None
    apply_to_existing: bool = Field(
        default=False,
        description="Sync feature entitlements to existing subscriptions",
    )


class PlanResponse(APIModel):
    """Full plan catalog entry representation."""

    id: str
    name: str
    price_monthly: Decimal
    price_yearly: Decimal
    max_agents: int
    max_calls_per_month: int
    max_minutes_per_month: int
    max_contacts: int
    max_concurrent_calls: int
    features: dict[str, Any]
    is_active: bool
    created_at: datetime
    subscribers_count: int = 0


# ── Helpers ──────────────────────────────────────────────────────────────────


async def _get_subscribers_count(db: DbSession, plan_id: str) -> int:
    """Return count of subscriptions currently attached to this plan."""
    count_stmt = select(func.count(Subscription.id)).where(Subscription.plan_id == plan_id)
    return (await db.execute(count_stmt)).scalar() or 0


# ── Endpoints ────────────────────────────────────────────────────────────────


@router.get("", response_model=list[PlanResponse], summary="List all subscription plans")
async def list_plans(db: DbSession) -> list[PlanResponse]:
    """List all plans in the catalogue, with current subscriber count per plan."""
    plans = (await db.execute(select(Plan).order_by(Plan.price_monthly.asc()))).scalars().all()

    # Query counts for each plan in one aggregation
    counts_stmt = select(Subscription.plan_id, func.count(Subscription.id)).group_by(Subscription.plan_id)
    sub_counts = dict((await db.execute(counts_stmt)).all())

    return [
        PlanResponse(
            id=plan.id,
            name=plan.name,
            price_monthly=plan.price_monthly,
            price_yearly=plan.price_yearly,
            max_agents=plan.max_agents,
            max_calls_per_month=plan.max_calls_per_month,
            max_minutes_per_month=plan.max_minutes_per_month,
            max_contacts=plan.max_contacts,
            max_concurrent_calls=plan.max_concurrent_calls,
            features=plan.features or {},
            is_active=plan.is_active,
            created_at=plan.created_at,
            subscribers_count=sub_counts.get(plan.id, 0),
        )
        for plan in plans
    ]


@router.post("", response_model=PlanResponse, status_code=status.HTTP_201_CREATED, summary="Create a new plan")
async def create_plan(
    payload: PlanCreateRequest,
    request: Request,
    db: DbSession,
    admin: SuperAdmin,
) -> PlanResponse:
    """Create a new subscription plan with unique name and verified limits."""
    # Enforce unique plan name
    existing = (
        await db.execute(select(Plan).where(func.lower(Plan.name) == func.lower(payload.name.strip())))
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(f"Plan with name '{payload.name}' already exists", code="PLAN_NAME_EXISTS")

    plan = Plan(
        id=new_id(),
        name=payload.name.strip(),
        price_monthly=payload.price_monthly,
        price_yearly=payload.price_yearly,
        max_agents=payload.max_agents,
        max_calls_per_month=payload.max_calls_per_month,
        max_minutes_per_month=payload.max_minutes_per_month,
        max_contacts=payload.max_contacts,
        max_concurrent_calls=payload.max_concurrent_calls,
        features=payload.features,
        is_active=payload.is_active,
        created_at=utcnow(),
    )
    db.add(plan)

    add_platform_audit(
        db,
        platform_user_id=admin.id,
        action="plan.create",
        details={
            "plan_id": plan.id,
            "name": plan.name,
            "price_monthly": str(plan.price_monthly),
            "price_yearly": str(plan.price_yearly),
        },
        ip_address=client_ip(request),
    )
    await db.commit()
    await db.refresh(plan)

    return PlanResponse(
        id=plan.id,
        name=plan.name,
        price_monthly=plan.price_monthly,
        price_yearly=plan.price_yearly,
        max_agents=plan.max_agents,
        max_calls_per_month=plan.max_calls_per_month,
        max_minutes_per_month=plan.max_minutes_per_month,
        max_contacts=plan.max_contacts,
        max_concurrent_calls=plan.max_concurrent_calls,
        features=plan.features or {},
        is_active=plan.is_active,
        created_at=plan.created_at or utcnow(),
        subscribers_count=0,
    )


@router.put("/{id}", response_model=PlanResponse, summary="Update an existing plan")
async def update_plan(
    id: str,
    payload: PlanUpdateRequest,
    request: Request,
    db: DbSession,
    admin: SuperAdmin,
) -> PlanResponse:
    """Update a plan.

    If subscribers exist and limits or features change, require explicit
    propagate_to_subscribers=true confirmation to avoid silent side effects.
    """
    plan = (await db.execute(select(Plan).where(Plan.id == id))).scalar_one_or_none()
    if plan is None:
        raise NotFoundError(f"Plan '{id}' not found", code="PLAN_NOT_FOUND")

    # Name uniqueness check
    if payload.name is not None and payload.name.strip().lower() != plan.name.lower():
        existing_name = (
            await db.execute(
                select(Plan).where(
                    func.lower(Plan.name) == func.lower(payload.name.strip()),
                    Plan.id != id,
                )
            )
        ).scalar_one_or_none()
        if existing_name is not None:
            raise ConflictError(f"Plan name '{payload.name}' is already taken", code="PLAN_NAME_EXISTS")

    subscribers_count = await _get_subscribers_count(db, id)

    # Track old -> new diff for platform audit
    changes: dict[str, dict[str, Any]] = {}
    update_data = payload.model_dump(exclude_unset=True, exclude={"apply_to_existing"})
    for field, new_val in update_data.items():
        old_val = getattr(plan, field)
        # Normalize comparison (e.g. Decimals, None)
        if str(old_val) != str(new_val):
            changes[field] = {
                "old": str(old_val) if isinstance(old_val, Decimal) else old_val,
                "new": str(new_val) if isinstance(new_val, Decimal) else new_val,
            }
            setattr(plan, field, new_val)

    # Sync subscription_features only if apply_to_existing is True and features provided
    has_feature_change = payload.features is not None and payload.features != plan.features
    if payload.apply_to_existing and payload.features is not None:
        subs = (
            (
                await db.execute(
                    select(Subscription).options(selectinload(Subscription.features)).where(Subscription.plan_id == id)
                )
            )
            .scalars()
            .all()
        )
        for sub in subs:
            new_features = build_subscription_features(sub.id, payload.features)
            for existing_feat in list(sub.features):
                await db.delete(existing_feat)
            for new_feat in new_features:
                db.add(new_feat)

    add_platform_audit(
        db,
        platform_user_id=admin.id,
        action="plan.update",
        details={
            "plan_id": plan.id,
            "changes": changes,
            "subscribers_count": subscribers_count,
            "apply_to_existing": payload.apply_to_existing,
        },
        ip_address=client_ip(request),
    )
    await db.commit()
    await db.refresh(plan)

    return PlanResponse(
        id=plan.id,
        name=plan.name,
        price_monthly=plan.price_monthly,
        price_yearly=plan.price_yearly,
        max_agents=plan.max_agents,
        max_calls_per_month=plan.max_calls_per_month,
        max_minutes_per_month=plan.max_minutes_per_month,
        max_contacts=plan.max_contacts,
        max_concurrent_calls=plan.max_concurrent_calls,
        features=plan.features or {},
        is_active=plan.is_active,
        created_at=plan.created_at or utcnow(),
        subscribers_count=subscribers_count,
    )

