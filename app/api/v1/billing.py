import logging
import uuid
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.deps import CurrentUser, DbSession, RedisClient, require_org_admin, require_permission
from app.config import settings
from app.core.exceptions import AppError, ConflictError, NotFoundError, RateLimitedError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models import Plan, Subscription, UsageRecord
from app.models.enums import (
    BillingCycle,
    MinuteGrantStatus,
    MinutePackTransactionStatus,
    PaymentGateway as PaymentGatewayEnum,
    SubscriptionStatus,
)
from app.models.minute_grant import MinuteGrant
from app.models.minute_pack import MinutePack
from app.models.minute_pack_transaction import MinutePackTransaction
from app.redis_client import org_key
from app.services.quota_meter_service import QuotaMeterService
from app.services.usage_notification_service import calculate_org_capacity_and_usage
from app.schemas.billing import (
    BillingUsageResponse,
    PlanResponse,
    SubscriptionResponse,
    UpgradeOrderResponse,
    UpgradeRequest,
    UpgradeVerifyRequest,
    UsageRecordResponse,
)
from app.schemas.minute_pack import (
    MinutePackPurchaseRequest,
    MinutePackPurchaseResponse,
    MinutePackTransactionResponse,
    TenantMinutePackResponse,
)
from app.services.billing_service import (
    PaymentGateway,
    format_subscription_response,
    get_payment_gateway,
    rebuild_features_preserving_usage,
    validate_upgrade_eligibility,
)
from app.services.rate_limiter import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["Billing & Subscription"])

CanRead = [Depends(require_permission("billing", "read"))]
CanWriteBilling = [Depends(require_org_admin)]


@router.get("/subscription", response_model=SubscriptionResponse, dependencies=CanRead, summary="Get current organization's active subscription and features")
async def get_subscription(current_user: CurrentUser, db: DbSession) -> SubscriptionResponse:
    stmt = (
        select(Subscription)
        .options(selectinload(Subscription.plan), selectinload(Subscription.features))
        .where(Subscription.organization_id == current_user.organization_id)
    )
    sub = (await db.execute(stmt)).scalar_one_or_none()
    if not sub:
        raise NotFoundError("Subscription not found for this organization")

    return format_subscription_response(sub)


@router.get(
    "/usage",
    response_model=BillingUsageResponse,
    dependencies=CanRead,
    summary="Get organization calling quota usage and remaining minutes",
)
async def get_billing_usage(
    current_user: CurrentUser,
    db: DbSession,
    redis: RedisClient,
) -> BillingUsageResponse:
    """
    Detailed calling quota usage report for the tenant.
    Aggregates subscription plan minutes, active add-on grant balances,
    earliest grant expiry, and live reserved seconds from Redis.
    """
    org_id = current_user.organization_id
    now = utcnow()

    # 1. Authoritative Postgres metrics
    stats = await calculate_org_capacity_and_usage(db, org_id, now)

    # 2. Query earliest expiry among active grants
    next_expiry_stmt = (
        select(func.min(MinuteGrant.expires_at))
        .where(
            MinuteGrant.organization_id == org_id,
            MinuteGrant.status == MinuteGrantStatus.ACTIVE,
            MinuteGrant.expires_at.is_not(None),
            MinuteGrant.expires_at > now,
        )
    )
    next_addon_expiry = (await db.execute(next_expiry_stmt)).scalar_one_or_none()

    # 3. Read live active calls reserved seconds from Redis
    try:
        active_reserved_raw = await redis.get(QuotaMeterService.key_reserved(org_id))
        active_reserved_s = int(active_reserved_raw or 0)
    except Exception:
        active_reserved_s = 0

    if stats["is_unlimited"]:
        plan_min_total = -1.0
        plan_min_used = 0.0
        addon_min_rem = 0.0
        total_rem = -1.0
        pct_used = 0.0
    else:
        plan_min_total = round(stats["plan_total_s"] / 60.0, 1)
        plan_min_used = round(stats["plan_used_s"] / 60.0, 1)
        addon_min_rem = round(stats["addon_remaining_s"] / 60.0, 1)
        total_rem = round(stats["total_remaining_s"] / 60.0, 1)
        pct_used = stats["percent_used"]

    return BillingUsageResponse(
        plan_minutes_total=plan_min_total,
        plan_minutes_used=plan_min_used,
        addon_minutes_remaining=addon_min_rem,
        total_remaining=total_rem,
        percent_used=pct_used,
        next_addon_expiry=next_addon_expiry,
        cycle_start=stats["period_start"],
        cycle_end=stats["period_end"],
        active_calls_reserved_seconds=active_reserved_s,
    )



@router.get("/plans", response_model=list[PlanResponse], dependencies=CanRead, summary="List available subscription plans")
async def list_plans(db: DbSession) -> list[PlanResponse]:
    stmt = select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.price_monthly.asc())
    plans = (await db.execute(stmt)).scalars().all()
    return [PlanResponse.model_validate(p) for p in plans]


@router.get(
    "/minute-packs",
    response_model=list[TenantMinutePackResponse],
    dependencies=CanRead,
    summary="List available add-on minute packages",
)
async def list_minute_packs(db: DbSession) -> list[TenantMinutePackResponse]:
    """
    List active add-on minute packages available for tenant purchase.
    Filters: is_active = true and deleted_at IS NULL, ordered by sort_order.
    Exposes only tenant-safe catalogue attributes (no admin or created_by fields).
    """
    from app.models.minute_pack import MinutePack

    stmt = (
        select(MinutePack)
        .where(
            MinutePack.is_active.is_(True),
            MinutePack.deleted_at.is_(None),
        )
        .order_by(MinutePack.sort_order.asc(), MinutePack.created_at.asc())
    )
    packs = (await db.execute(stmt)).scalars().all()
    return [
        TenantMinutePackResponse(
            id=p.id,
            name=p.name,
            description=p.description,
            minutes=p.minutes,
            price_paise=p.price_paise,
            currency=p.currency,
            validity_days=p.validity_days,
        )
        for p in packs
    ]


@router.post(
    "/minute-packs/purchase",
    response_model=MinutePackPurchaseResponse,
    dependencies=CanWriteBilling,
    summary="Initiate add-on minute pack purchase via Razorpay",
)
async def purchase_minute_pack(
    payload: MinutePackPurchaseRequest,
    current_user: CurrentUser,
    db: DbSession,
    redis: RedisClient,
    gateway: Annotated[PaymentGateway, Depends(get_payment_gateway)],
) -> MinutePackPurchaseResponse:
    """
    Initiate purchase of an add-on minute pack by creating a Razorpay order.

    Security & Idempotency Rules:
    1. Multi-tenant isolation: organization_id is retrieved exclusively from authenticated JWT context.
    2. Price snapshot rule: pack price, minutes, and name are retrieved from the DB row;
       any amount or quota submitted by the client is completely ignored.
    3. Rate limiting: strictly enforces max 10 purchase attempts per organization per hour (3600s).
    4. Audit trail: records MinutePackTransaction in CREATED status before returning.
       If Razorpay order creation fails, marks transaction FAILED with the reason and raises an error
       so no orphan CREATED records remain.
    """
    # 1. Enforce rate limiting: 10 purchases per org per hour
    rate_limit_key = org_key(current_user.organization_id, "ratelimit", "minute_pack_purchase")
    rate_result = await SlidingWindowRateLimiter(redis).hit(rate_limit_key, limit=10, window_seconds=3600)
    if not rate_result.allowed:
        raise RateLimitedError(
            "Too many purchase attempts. Maximum 10 attempts allowed per hour.",
            retry_after_seconds=rate_result.retry_after_seconds,
        )

    # 2. Load the pack: must exist, not be soft-deleted, and be active
    stmt = select(MinutePack).where(MinutePack.id == payload.minute_pack_id)
    pack = (await db.execute(stmt)).scalar_one_or_none()
    if not pack or pack.deleted_at is not None:
        raise NotFoundError(f"Minute pack '{payload.minute_pack_id}' not found", code="MINUTE_PACK_NOT_FOUND")
    if not pack.is_active:
        raise ConflictError("Minute pack is inactive and not available for purchase", code="MINUTE_PACK_INACTIVE")

    # 3. Snapshot values: ALWAYS from database row
    tx_id = new_id()
    idempotency_key = str(uuid.uuid4())
    amount_paise = pack.price_paise
    currency = pack.currency

    tx = MinutePackTransaction(
        id=tx_id,
        organization_id=current_user.organization_id,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=None,
        amount_paise=amount_paise,
        currency=currency,
        minutes_snapshot=pack.minutes,
        validity_days_snapshot=pack.validity_days,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.CREATED,
        idempotency_key=idempotency_key,
    )

    # 4. Create Razorpay order with discriminator notes
    receipt = f"mp_{tx_id[:10]}_{int(utcnow().timestamp())}"
    notes = {
        "purpose": "minute_pack",
        "transaction_id": tx_id,
        "organization_id": current_user.organization_id,
    }

    try:
        order = await gateway.create_order(
            amount=amount_paise,
            currency=currency,
            receipt=receipt,
            notes=notes,
        )
        tx.provider_order_id = order["id"]
        db.add(tx)
        await db.commit()
        await db.refresh(tx)
    except Exception as exc:
        logger.error(
            "Razorpay order creation failed for org %s pack %s: %s",
            current_user.organization_id,
            pack.id,
            exc,
        )
        tx.status = MinutePackTransactionStatus.FAILED
        tx.failure_reason = str(exc)
        db.add(tx)
        await db.commit()
        if isinstance(exc, AppError):
            raise
        raise AppError(
            f"Failed to create payment order with gateway: {exc}",
            code="PAYMENT_GATEWAY_ERROR",
            status_code=502,
        )

    # 5. Return order credentials for client checkout (never return secrets)
    return MinutePackPurchaseResponse(
        order_id=order["id"],
        amount_paise=amount_paise,
        currency=currency,
        key_id=settings.RAZORPAY_KEY_ID,
        transaction_id=tx.id,
    )


@router.get(
    "/minute-packs/transactions",
    response_model=list[MinutePackTransactionResponse],
    dependencies=CanRead,
    summary="List organization's minute pack transactions (Tenant)",
)
async def list_minute_pack_transactions(
    current_user: CurrentUser,
    db: DbSession,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[MinutePackTransactionResponse]:
    """
    List tenant's own minute pack purchase transactions.
    Strictly scoped to current_user.organization_id, ordered newest first.
    """
    stmt = (
        select(MinutePackTransaction)
        .where(MinutePackTransaction.organization_id == current_user.organization_id)
        .order_by(MinutePackTransaction.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    txs = (await db.execute(stmt)).scalars().all()
    return [MinutePackTransactionResponse.model_validate(t) for t in txs]


@router.get(
    "/usage/records",
    response_model=list[UsageRecordResponse],
    dependencies=CanRead,
    summary="Get monthly usage records",
)
async def get_usage_records(current_user: CurrentUser, db: DbSession) -> list[UsageRecordResponse]:
    stmt = (
        select(UsageRecord)
        .where(UsageRecord.organization_id == current_user.organization_id)
        .order_by(UsageRecord.period_month.desc())
    )
    records = (await db.execute(stmt)).scalars().all()
    return [UsageRecordResponse.model_validate(r) for r in records]


async def _execute_upgrade_verification(
    payload: UpgradeVerifyRequest | UpgradeRequest,
    current_user: CurrentUser,
    db: DbSession,
    gateway: PaymentGateway,
    request: Request,
) -> SubscriptionResponse:
    if not payload.razorpay_order_id or not payload.razorpay_payment_id or not payload.razorpay_signature:
        raise AppError("Missing Razorpay payment verification details", code="INVALID_PAYMENT_DETAILS")

    # Step 2 verification BEFORE any DB write
    is_valid = gateway.verify_payment_signature(
        order_id=payload.razorpay_order_id,
        payment_id=payload.razorpay_payment_id,
        signature=payload.razorpay_signature,
    )
    if not is_valid:
        raise AppError("Invalid payment signature", code="PAYMENT_VERIFICATION_FAILED")

    # Load target plan
    stmt_plan = select(Plan).where(Plan.id == payload.plan_id)
    target_plan = (await db.execute(stmt_plan)).scalar_one_or_none()
    if not target_plan:
        raise NotFoundError("Plan not found")

    # Load current subscription
    stmt_sub = (
        select(Subscription)
        .options(selectinload(Subscription.plan), selectinload(Subscription.features))
        .where(Subscription.organization_id == current_user.organization_id)
    )
    sub = (await db.execute(stmt_sub)).scalar_one_or_none()
    if not sub:
        raise NotFoundError("Subscription not found for this organization")

    # Idempotency: if this payment ID was already applied, return current subscription immediately
    if sub.metadata_ and sub.metadata_.get("razorpay_payment_id") == payload.razorpay_payment_id:
        return format_subscription_response(sub)

    validate_upgrade_eligibility(sub, target_plan, payload.billing_cycle)

    now = utcnow()
    old_plan_id = sub.plan_id
    old_cycle = sub.billing_cycle
    old_status = sub.status

    sub.plan_id = target_plan.id
    sub.plan = target_plan
    sub.billing_cycle = payload.billing_cycle
    sub.status = SubscriptionStatus.ACTIVE
    sub.payment_gateway = PaymentGatewayEnum.RAZORPAY
    sub.current_period_start = now
    period_days = 365 if payload.billing_cycle == BillingCycle.YEARLY else 30
    sub.current_period_end = now + timedelta(days=period_days)

    metadata = dict(sub.metadata_ or {})
    metadata["razorpay_payment_id"] = payload.razorpay_payment_id
    metadata["razorpay_order_id"] = payload.razorpay_order_id
    sub.metadata_ = metadata

    rebuild_features_preserving_usage(sub, target_plan.features or {})

    # Audit trail for v1 middleware
    request.state.audit_action = "billing.upgrade"
    request.state.audit_resource = ("subscription", sub.id)
    request.state.audit_changes = {
        "plan_id": {"old": old_plan_id, "new": target_plan.id},
        "billing_cycle": {"old": old_cycle.value, "new": payload.billing_cycle.value},
        "status": {"old": old_status.value, "new": SubscriptionStatus.ACTIVE.value},
    }

    await db.commit()

    # Step 7: Trigger on_minutes_credited hook to resume PAUSED_QUOTA campaigns
    try:
        from app.services.minute_credit_hooks import on_minutes_credited
        await on_minutes_credited(sub.organization_id, db=db, redis=None)
    except Exception as hook_err:
        logger.warning("_execute_upgrade_verification: on_minutes_credited error: %s", hook_err)

    if isinstance(db, AsyncSession):
        stmt_reload = (
            select(Subscription)
            .options(selectinload(Subscription.plan), selectinload(Subscription.features))
            .where(Subscription.id == sub.id)
        )
        reloaded = (await db.execute(stmt_reload)).scalar_one_or_none()
        if reloaded:
            sub = reloaded
    else:
        await db.refresh(sub)
    return format_subscription_response(sub)


@router.post(
    "/upgrade",
    response_model=UpgradeOrderResponse | SubscriptionResponse,
    dependencies=CanWriteBilling,
    summary="Upgrade subscription (Step 1 order creation or Step 2 activation)",
)
async def upgrade_subscription(
    payload: UpgradeRequest,
    current_user: CurrentUser,
    db: DbSession,
    request: Request,
    gateway: Annotated[PaymentGateway, Depends(get_payment_gateway)],
) -> UpgradeOrderResponse | SubscriptionResponse:
    # If signature is provided, execute Step 2 verification & activation
    if payload.razorpay_signature is not None:
        return await _execute_upgrade_verification(payload, current_user, db, gateway, request)

    # Step 1: Create Order
    stmt_plan = select(Plan).where(Plan.id == payload.plan_id)
    target_plan = (await db.execute(stmt_plan)).scalar_one_or_none()
    if not target_plan:
        raise NotFoundError("Plan not found")

    stmt_sub = (
        select(Subscription)
        .options(selectinload(Subscription.plan), selectinload(Subscription.features))
        .where(Subscription.organization_id == current_user.organization_id)
    )
    sub = (await db.execute(stmt_sub)).scalar_one_or_none()
    if not sub:
        raise NotFoundError("Subscription not found for this organization")

    validate_upgrade_eligibility(sub, target_plan, payload.billing_cycle)

    price = target_plan.price_yearly if payload.billing_cycle == BillingCycle.YEARLY else target_plan.price_monthly
    amount_paise = int(price * 100)
    receipt = f"rcpt_{sub.id[:10]}_{int(utcnow().timestamp())}"

    order = await gateway.create_order(
        amount=amount_paise,
        currency="INR",
        receipt=receipt,
        notes={
            "organization_id": current_user.organization_id,
            "plan_id": target_plan.id,
            "billing_cycle": payload.billing_cycle.value,
        },
    )

    return UpgradeOrderResponse(
        order_id=order["id"],
        amount=amount_paise,
        currency="INR",
        key_id=settings.RAZORPAY_KEY_ID,
        plan_id=target_plan.id,
        plan_name=target_plan.name,
        billing_cycle=payload.billing_cycle,
    )


@router.post(
    "/upgrade/verify",
    response_model=SubscriptionResponse,
    dependencies=CanWriteBilling,
    summary="Verify payment and activate upgrade (Step 2 explicit endpoint)",
)
async def verify_upgrade(
    payload: UpgradeVerifyRequest,
    current_user: CurrentUser,
    db: DbSession,
    request: Request,
    gateway: Annotated[PaymentGateway, Depends(get_payment_gateway)],
) -> SubscriptionResponse:
    return await _execute_upgrade_verification(payload, current_user, db, gateway, request)
