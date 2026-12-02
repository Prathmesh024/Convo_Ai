"""Subscription helpers and Payment Gateway integration for billing."""

from datetime import timedelta
import hashlib
import hmac
import logging
from typing import Any, Protocol, runtime_checkable

import httpx

from app.config import settings
from app.core.exceptions import AppError, ConflictError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models import Plan, Subscription, SubscriptionFeature
from app.models.enums import BillingCycle, PaymentGateway as PaymentGatewayEnum, SubscriptionStatus
from app.schemas.billing import SubscriptionFeatureResponse, SubscriptionResponse

logger = logging.getLogger(__name__)


def _feature_name(key: str) -> str:
    return key.replace("_", " ").title()


def build_subscription_features(subscription_id: str, features: dict[str, Any]) -> list[SubscriptionFeature]:
    """Expand ``plans.features`` into ``subscription_features`` rows.

    Accepted value shapes::

        "webhooks": true                         → enabled, not metered
        "knowledge_bases": 3                     → enabled, limit 3 (-1 = unlimited)
        "custom_voices": {"enabled": false, "limit": 5, "name": "Custom Voices", "metadata": {...}}
    """
    rows: list[SubscriptionFeature] = []
    for key, value in sorted(features.items()):
        enabled, limit, name, metadata = True, None, _feature_name(key), None
        if isinstance(value, bool):
            enabled = value
        elif isinstance(value, int):
            limit = value
        elif isinstance(value, dict):
            enabled = bool(value.get("enabled", True))
            limit = value.get("limit")
            name = str(value.get("name") or name)
            metadata = value.get("metadata")
        rows.append(
            SubscriptionFeature(
                id=new_id(),
                subscription_id=subscription_id,
                feature_key=key,
                feature_name=name,
                is_enabled=enabled,
                limit_value=limit,
                used_value=0,
                metadata_=metadata,
            )
        )
    return rows


def build_trial_subscription(*, organization_id: str, plan: Plan) -> Subscription:
    now = utcnow()
    subscription = Subscription(
        id=new_id(),
        organization_id=organization_id,
        plan_id=plan.id,
        status=SubscriptionStatus.TRIAL,
        billing_cycle=BillingCycle.MONTHLY,
        current_period_start=now,
        current_period_end=now + timedelta(days=settings.TRIAL_PERIOD_DAYS),
    )
    subscription.features = build_subscription_features(subscription.id, plan.features or {})
    return subscription


def rebuild_features_preserving_usage(
    subscription: Subscription,
    new_plan_features: dict[str, Any],
) -> list[SubscriptionFeature]:
    """Rebuild subscription features based on the new plan while preserving existing used_value."""
    existing_by_key = {f.feature_key: f for f in (subscription.features or [])}
    updated_features: list[SubscriptionFeature] = []

    for key, value in sorted(new_plan_features.items()):
        enabled, limit, name, metadata = True, None, _feature_name(key), None
        if isinstance(value, bool):
            enabled = value
        elif isinstance(value, int):
            limit = value
        elif isinstance(value, dict):
            enabled = bool(value.get("enabled", True))
            limit = value.get("limit")
            name = str(value.get("name") or name)
            metadata = value.get("metadata")

        if key in existing_by_key:
            feat = existing_by_key[key]
            feat.feature_name = name
            feat.is_enabled = enabled
            feat.limit_value = limit
            feat.metadata_ = metadata
            updated_features.append(feat)
        else:
            feat = SubscriptionFeature(
                id=new_id(),
                subscription_id=subscription.id,
                feature_key=key,
                feature_name=name,
                is_enabled=enabled,
                limit_value=limit,
                used_value=0,
                metadata_=metadata,
            )
            updated_features.append(feat)

    subscription.features = updated_features
    return updated_features


def validate_upgrade_eligibility(
    current_sub: Subscription,
    target_plan: Plan,
    target_cycle: BillingCycle,
) -> None:
    """Validate that upgrading from current subscription to target plan & cycle is allowed."""
    if not target_plan.is_active:
        raise AppError("Selected plan is not available for purchase", code="PLAN_INACTIVE")

    if current_sub.status == SubscriptionStatus.TRIAL:
        return

    current_plan = current_sub.plan
    if not current_plan:
        return

    current_annual = (
        current_plan.price_yearly
        if current_sub.billing_cycle == BillingCycle.YEARLY
        else current_plan.price_monthly * 12
    )
    target_annual = (
        target_plan.price_yearly
        if target_cycle == BillingCycle.YEARLY
        else target_plan.price_monthly * 12
    )

    if current_sub.plan_id == target_plan.id and current_sub.billing_cycle == target_cycle:
        raise ConflictError("Organization is already on this plan and billing cycle")

    if target_annual < current_annual:
        raise ConflictError("Downgrades are not permitted via self-serve upgrade")


def format_subscription_response(sub: Subscription) -> SubscriptionResponse:
    features = [
        SubscriptionFeatureResponse(
            feature_key=f.feature_key,
            feature_name=f.feature_name,
            is_enabled=f.is_enabled,
            limit_value=f.limit_value,
            used_value=f.used_value,
        )
        for f in (sub.features or [])
    ]
    return SubscriptionResponse(
        id=sub.id,
        organization_id=sub.organization_id,
        plan_id=sub.plan_id,
        plan_name=sub.plan.name if sub.plan else "Unknown",
        status=sub.status,
        billing_cycle=sub.billing_cycle,
        current_period_start=sub.current_period_start,
        current_period_end=sub.current_period_end,
        payment_gateway=sub.payment_gateway,
        features=features,
    )


from redis.asyncio import Redis
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import (
    MinuteGrantSource,
    MinuteGrantStatus,
    MinuteLedgerEntryType,
    MinutePackTransactionStatus,
)
from app.models.minute_grant import MinuteGrant
from app.models.minute_ledger import MinuteLedger
from app.models.minute_pack_transaction import MinutePackTransaction
from app.services.minute_credit_hooks import on_minutes_credited
from app.services.quota_meter_service import QuotaMeterService


# ── Payment Gateway Protocol & Razorpay Implementation ──────────────────────────


@runtime_checkable
class PaymentGateway(Protocol):
    """Protocol for payment gateways."""

    async def create_order(
        self,
        amount: int,
        currency: str = "INR",
        receipt: str | None = None,
        notes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Create a payment order on the gateway."""
        ...

    async def fetch_order(self, order_id: str) -> dict[str, Any]:
        """Fetch details of an order from the gateway."""
        ...

    async def fetch_order_payments(self, order_id: str) -> dict[str, Any]:
        """Fetch payments associated with an order."""
        ...

    def verify_payment_signature(
        self,
        order_id: str,
        payment_id: str,
        signature: str,
    ) -> bool:
        """Verify HMAC-SHA256 signature returned by client checkout."""
        ...


class RazorpayGateway:
    """Razorpay implementation using httpx and hmac."""

    def __init__(self, key_id: str | None = None, key_secret: str | None = None) -> None:
        self.key_id = key_id or settings.RAZORPAY_KEY_ID
        raw_secret = key_secret if key_secret is not None else settings.RAZORPAY_KEY_SECRET
        if raw_secret is not None and hasattr(raw_secret, "get_secret_value"):
            self.key_secret = raw_secret.get_secret_value()
        else:
            self.key_secret = raw_secret

    async def create_order(
        self,
        amount: int,
        currency: str = "INR",
        receipt: str | None = None,
        notes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.key_id or not self.key_secret:
            raise AppError("Payment gateway is not configured", code="GATEWAY_NOT_CONFIGURED", status_code=503)

        url = "https://api.razorpay.com/v1/orders"
        data: dict[str, Any] = {"amount": amount, "currency": currency}
        if receipt:
            data["receipt"] = receipt
        if notes:
            data["notes"] = notes

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, json=data, auth=(self.key_id, self.key_secret))
            if resp.status_code >= 400:
                logger.error("Razorpay order creation failed: %s %s", resp.status_code, resp.text)
                raise AppError(
                    "Failed to create payment order with gateway",
                    code="PAYMENT_GATEWAY_ERROR",
                    status_code=502,
                )
            return resp.json()

    async def fetch_order(self, order_id: str) -> dict[str, Any]:
        if not self.key_id or not self.key_secret:
            raise AppError("Payment gateway is not configured", code="GATEWAY_NOT_CONFIGURED", status_code=503)

        url = f"https://api.razorpay.com/v1/orders/{order_id}"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, auth=(self.key_id, self.key_secret))
            if resp.status_code >= 400:
                logger.error("Razorpay fetch order failed: %s %s", resp.status_code, resp.text)
                raise AppError(
                    "Failed to fetch order from gateway",
                    code="PAYMENT_GATEWAY_ERROR",
                    status_code=502,
                )
            return resp.json()

    async def fetch_order_payments(self, order_id: str) -> dict[str, Any]:
        if not self.key_id or not self.key_secret:
            raise AppError("Payment gateway is not configured", code="GATEWAY_NOT_CONFIGURED", status_code=503)

        url = f"https://api.razorpay.com/v1/orders/{order_id}/payments"
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(url, auth=(self.key_id, self.key_secret))
            if resp.status_code >= 400:
                logger.error("Razorpay fetch order payments failed: %s %s", resp.status_code, resp.text)
                raise AppError(
                    "Failed to fetch order payments from gateway",
                    code="PAYMENT_GATEWAY_ERROR",
                    status_code=502,
                )
            return resp.json()

    def verify_payment_signature(
        self,
        order_id: str,
        payment_id: str,
        signature: str,
    ) -> bool:
        if not self.key_secret or not signature or not order_id or not payment_id:
            return False
        msg = f"{order_id}|{payment_id}".encode("utf-8")
        expected_sig = hmac.new(self.key_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected_sig, signature)


def get_payment_gateway() -> PaymentGateway:
    return RazorpayGateway()


def verify_webhook_signature(
    raw_body: bytes,
    signature: str | None,
    secret: str | None = None,
) -> bool:
    """
    Verify Razorpay webhook HMAC-SHA256 signature on the raw request body.

    Uses settings.RAZORPAY_WEBHOOK_SECRET (falling back to RAZORPAY_KEY_SECRET).
    """
    if not signature or not raw_body:
        return False

    webhook_secret = secret
    if not webhook_secret:
        raw = settings.RAZORPAY_WEBHOOK_SECRET
        if raw is not None and hasattr(raw, "get_secret_value"):
            webhook_secret = raw.get_secret_value()
        elif raw is not None:
            webhook_secret = str(raw)
        else:
            key_raw = settings.RAZORPAY_KEY_SECRET
            if key_raw is not None and hasattr(key_raw, "get_secret_value"):
                webhook_secret = key_raw.get_secret_value()
            elif key_raw is not None:
                webhook_secret = str(key_raw)

    if not webhook_secret:
        logger.warning("No Razorpay webhook secret configured; rejecting webhook")
        return False

    expected_sig = hmac.new(webhook_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected_sig, signature)


async def credit_paid_transaction(
    db: AsyncSession,
    transaction: MinutePackTransaction,
    *,
    payment_id: str | None = None,
    raw_payload: dict[str, Any] | None = None,
    redis: Redis | None = None,
) -> bool:
    """
    Atomic fulfillment of a paid MinutePackTransaction:
    1. Locks and validates the transaction row with SELECT ... FOR UPDATE.
    2. Idempotency guard: If status is already PAID, returns True immediately without duplicate grants.
    3. Transitions transaction status to PAID, stores provider_payment_id, paid_at, and raw_webhook_payload.
    4. Creates active MinuteGrant from the transaction's immutable snapshot (minutes_snapshot * 60).
    5. Appends an immutable MinuteLedger(GRANT) audit row with calculated running balance.
    6. Commits the database transaction (PostgreSQL is the source of truth).
    7. Atomically increments Redis limit_s via QuotaMeterService.increase_limit (with rebuild_from_db fallback).
    8. Dispatches the on_minutes_credited event hook for campaign unpausing.
    """
    stmt = (
        select(MinutePackTransaction)
        .where(MinutePackTransaction.id == transaction.id)
        .with_for_update()
    )
    tx = (await db.execute(stmt)).scalar_one_or_none()
    if tx is None:
        logger.warning("credit_paid_transaction: Transaction %s not found", transaction.id)
        return False

    if tx.status == MinutePackTransactionStatus.PAID:
        logger.info("credit_paid_transaction: Transaction %s is already PAID; skipping idempotent credit", tx.id)
        return True

    now = utcnow()
    tx.status = MinutePackTransactionStatus.PAID
    if payment_id:
        tx.provider_payment_id = payment_id
    if raw_payload:
        tx.raw_webhook_payload = raw_payload
    tx.paid_at = now

    seconds_granted = tx.minutes_snapshot * 60
    expires_at = (now + timedelta(days=tx.validity_days_snapshot)) if tx.validity_days_snapshot else None

    grant = MinuteGrant(
        id=new_id(),
        organization_id=tx.organization_id,
        source=MinuteGrantSource.ADDON_PURCHASE,
        minute_pack_id=tx.minute_pack_id,
        minute_pack_transaction_id=tx.id,
        seconds_granted=seconds_granted,
        seconds_used=0,
        expires_at=expires_at,
        status=MinuteGrantStatus.ACTIVE,
    )
    db.add(grant)

    stmt_latest = (
        select(MinuteLedger.balance_after_seconds)
        .where(MinuteLedger.organization_id == tx.organization_id)
        .order_by(MinuteLedger.created_at.desc(), MinuteLedger.id.desc())
        .limit(1)
    )
    latest_bal = (await db.execute(stmt_latest)).scalar_one_or_none()
    if latest_bal is not None and latest_bal >= 0:
        new_balance = latest_bal + seconds_granted
    elif latest_bal == -1:
        new_balance = -1
    else:
        active_sum = (
            await db.execute(
                select(func.coalesce(func.sum(MinuteGrant.seconds_granted - MinuteGrant.seconds_used), 0)).where(
                    MinuteGrant.organization_id == tx.organization_id,
                    MinuteGrant.status == MinuteGrantStatus.ACTIVE,
                    or_(MinuteGrant.expires_at.is_(None), MinuteGrant.expires_at > now),
                )
            )
        ).scalar_one()
        new_balance = int(active_sum) + seconds_granted

    ledger_row = MinuteLedger(
        id=new_id(),
        organization_id=tx.organization_id,
        call_id=None,
        minute_grant_id=grant.id,
        entry_type=MinuteLedgerEntryType.GRANT,
        seconds_delta=seconds_granted,
        balance_after_seconds=new_balance,
    )
    db.add(ledger_row)

    await db.commit()
    await db.refresh(tx)
    await db.refresh(grant)

    if redis is not None:
        try:
            quota_service = QuotaMeterService(redis)
            await quota_service.increase_limit(tx.organization_id, seconds_granted)
        except Exception as redis_exc:
            logger.error(
                "Redis increase_limit failed for org %s; falling back to rebuild_from_db: %s",
                tx.organization_id,
                redis_exc,
            )
            try:
                await QuotaMeterService(redis).rebuild_from_db(tx.organization_id, db)
            except Exception as fb_exc:
                logger.error("rebuild_from_db fallback failed for org %s: %s", tx.organization_id, fb_exc)

    await on_minutes_credited(tx.organization_id)
    return True
