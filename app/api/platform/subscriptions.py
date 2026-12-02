"""Super Admin subscription management & admin override endpoints (/api/platform/subscriptions)."""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api.deps import DbSession, client_ip, require_super_admin
from app.core.exceptions import AppError, NotFoundError
from app.core.ids import new_id
from app.models import PlatformUser, Subscription, SubscriptionFeature
from app.models.enums import BillingCycle, PaymentGateway, SubscriptionStatus
from app.schemas.common import APIModel
from app.services.audit_service import add_platform_audit

router = APIRouter(
    prefix="/subscriptions",
    tags=["Subscriptions (Super Admin)"],
    dependencies=[Depends(require_super_admin)],
)

SuperAdmin = Annotated[PlatformUser, Depends(require_super_admin)]


# ── Schemas ──────────────────────────────────────────────────────────────────


class FeatureOverrideItem(APIModel):
    """Override a single feature entitlement on a subscription."""

    feature_key: str = Field(..., min_length=1, max_length=100)
    is_enabled: bool | None = None
    limit_value: int | None = Field(default=None, ge=-1, description="-1 = unlimited, NULL = unmetered")
    metadata: dict[str, Any] | None = None


class SubscriptionAdminOverrideRequest(APIModel):
    """Payload for Super Admin overriding subscription limits, features, or expiry."""

    status: SubscriptionStatus | None = None
    billing_cycle: BillingCycle | None = None
    current_period_end: datetime | None = None
    admin_notes: str | None = None
    custom_limits: dict[str, int] | None = Field(
        default=None,
        description="Arbitrary custom resource limits, e.g. {'max_agents': 20, 'max_concurrent_calls': 10}",
    )
    features: list[FeatureOverrideItem] | None = Field(
        default=None,
        description="Feature entitlement overrides applied to subscription_features",
    )


class SubscriptionFeatureResponse(APIModel):
    """Feature entitlement response representation."""

    id: str
    feature_key: str
    feature_name: str
    is_enabled: bool
    limit_value: int | None = None
    used_value: int = 0
    metadata_: dict[str, Any] | None = None


class SubscriptionAdminResponse(APIModel):
    """Comprehensive subscription details view for Super Admin."""

    id: str
    organization_id: str
    plan_id: str
    plan_name: str | None = None
    status: SubscriptionStatus
    billing_cycle: BillingCycle
    current_period_start: datetime
    current_period_end: datetime
    payment_gateway: PaymentGateway | None = None
    gateway_subscription_id: str | None = None
    admin_notes: str | None = None
    managed_by_admin_id: str | None = None
    metadata_: dict[str, Any] | None = None
    features: list[SubscriptionFeatureResponse] = []
    created_at: datetime
    updated_at: datetime


# ── Helpers ──────────────────────────────────────────────────────────────────


def _build_subscription_response(sub: Subscription) -> SubscriptionAdminResponse:
    """Format subscription ORM instance into response schema."""
    features_resp = [
        SubscriptionFeatureResponse(
            id=f.id,
            feature_key=f.feature_key,
            feature_name=f.feature_name,
            is_enabled=f.is_enabled,
            limit_value=f.limit_value,
            used_value=f.used_value,
            metadata_=f.metadata_,
        )
        for f in sub.features
    ]
    return SubscriptionAdminResponse(
        id=sub.id,
        organization_id=sub.organization_id,
        plan_id=sub.plan_id,
        plan_name=sub.plan.name if sub.plan else None,
        status=sub.status,
        billing_cycle=sub.billing_cycle,
        current_period_start=sub.current_period_start,
        current_period_end=sub.current_period_end,
        payment_gateway=sub.payment_gateway,
        gateway_subscription_id=sub.gateway_subscription_id,
        admin_notes=sub.admin_notes,
        managed_by_admin_id=sub.managed_by_admin_id,
        metadata_=sub.metadata_,
        features=features_resp,
        created_at=sub.created_at,
        updated_at=sub.updated_at,
    )


# ── Endpoints ────────────────────────────────────────────────────────────────


@router.get("/{id}", response_model=SubscriptionAdminResponse, summary="Get subscription details")
async def get_subscription(id: str, db: DbSession) -> SubscriptionAdminResponse:
    """Retrieve full subscription details with eager-loaded plan and features."""
    stmt = (
        select(Subscription)
        .options(selectinload(Subscription.plan), selectinload(Subscription.features))
        .where(Subscription.id == id)
    )
    sub = (await db.execute(stmt)).scalar_one_or_none()
    if sub is None:
        raise NotFoundError(f"Subscription '{id}' not found", code="SUBSCRIPTION_NOT_FOUND")

    return _build_subscription_response(sub)


@router.patch("/{id}/admin-override", response_model=SubscriptionAdminResponse, summary="Super Admin override")
async def admin_override_subscription(
    id: str,
    payload: SubscriptionAdminOverrideRequest,
    request: Request,
    db: DbSession,
    admin: SuperAdmin,
) -> SubscriptionAdminResponse:
    """Override expiry date, status, limits, and feature entitlements for a subscription."""
    stmt = (
        select(Subscription)
        .options(selectinload(Subscription.plan), selectinload(Subscription.features))
        .where(Subscription.id == id)
    )
    sub = (await db.execute(stmt)).scalar_one_or_none()
    if sub is None:
        raise NotFoundError(f"Subscription '{id}' not found", code="SUBSCRIPTION_NOT_FOUND")

    changes: dict[str, dict[str, Any]] = {}

    # Validate and apply current_period_end (expiry)
    if payload.current_period_end is not None:
        # Strip timezone if needed to match DB column DateTime(timezone=False)
        target_end = payload.current_period_end.replace(tzinfo=None) if payload.current_period_end.tzinfo else payload.current_period_end
        if target_end <= sub.current_period_start:
            raise AppError(
                f"current_period_end ({target_end}) must be after current_period_start ({sub.current_period_start})",
                code="INVALID_PERIOD",
            )
        if sub.current_period_end != target_end:
            changes["current_period_end"] = {
                "old": sub.current_period_end.isoformat(),
                "new": target_end.isoformat(),
            }
            sub.current_period_end = target_end

    # Status override
    if payload.status is not None and payload.status != sub.status:
        changes["status"] = {"old": sub.status.value, "new": payload.status.value}
        sub.status = payload.status

    # Billing cycle override
    if payload.billing_cycle is not None and payload.billing_cycle != sub.billing_cycle:
        changes["billing_cycle"] = {"old": sub.billing_cycle.value, "new": payload.billing_cycle.value}
        sub.billing_cycle = payload.billing_cycle

    # Admin notes
    if payload.admin_notes is not None and payload.admin_notes != sub.admin_notes:
        changes["admin_notes"] = {"old": sub.admin_notes, "new": payload.admin_notes}
        sub.admin_notes = payload.admin_notes

    # Custom limits stored in metadata_["custom_limits"]
    if payload.custom_limits is not None:
        current_meta = dict(sub.metadata_ or {})
        old_custom = current_meta.get("custom_limits")
        current_meta["custom_limits"] = {**current_meta.get("custom_limits", {}), **payload.custom_limits}
        changes["custom_limits"] = {"old": old_custom, "new": current_meta["custom_limits"]}
        sub.metadata_ = current_meta

    # Feature overrides applied to subscription_features
    if payload.features is not None:
        features_by_key = {f.feature_key: f for f in sub.features}
        feature_changes: dict[str, Any] = {}

        for item in payload.features:
            feat = features_by_key.get(item.feature_key)
            if feat is not None:
                feat_old = {
                    "is_enabled": feat.is_enabled,
                    "limit_value": feat.limit_value,
                    "metadata": feat.metadata_,
                }
                if item.is_enabled is not None:
                    feat.is_enabled = item.is_enabled
                if item.limit_value is not None:
                    feat.limit_value = item.limit_value
                if item.metadata is not None:
                    feat.metadata_ = item.metadata
                feat_new = {
                    "is_enabled": feat.is_enabled,
                    "limit_value": feat.limit_value,
                    "metadata": feat.metadata_,
                }
                feature_changes[item.feature_key] = {"old": feat_old, "new": feat_new}
            else:
                # Add new feature row for this subscription
                new_feat = SubscriptionFeature(
                    id=new_id(),
                    subscription_id=sub.id,
                    feature_key=item.feature_key,
                    feature_name=item.feature_key.replace("_", " ").title(),
                    is_enabled=item.is_enabled if item.is_enabled is not None else True,
                    limit_value=item.limit_value,
                    used_value=0,
                    metadata_=item.metadata,
                )
                db.add(new_feat)
                sub.features.append(new_feat)
                feature_changes[item.feature_key] = {
                    "old": None,
                    "new": {
                        "is_enabled": new_feat.is_enabled,
                        "limit_value": new_feat.limit_value,
                        "metadata": new_feat.metadata_,
                    },
                }

        if feature_changes:
            changes["features"] = feature_changes

    # Record managing admin
    sub.managed_by_admin_id = admin.id

    # Log to platform_audit_logs with old -> new values
    add_platform_audit(
        db,
        platform_user_id=admin.id,
        action="subscription.admin_override",
        target_org_id=sub.organization_id,
        details={
            "subscription_id": sub.id,
            "changes": changes,
        },
        ip_address=client_ip(request),
    )
    await db.commit()
    await db.refresh(sub)

    return _build_subscription_response(sub)
