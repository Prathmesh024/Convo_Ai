"""Tests for Module 6: Billing Upgrade with Razorpay & Webhooks Guard."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import Response

from app.api.v1.billing import (
    _execute_upgrade_verification,
    upgrade_subscription,
    verify_upgrade,
)
from app.api.v1.webhooks import register_webhook_endpoint
from app.config import settings
from app.core.exceptions import AppError, ConflictError, NotFoundError, PermissionDeniedError
from app.core.time import utcnow
from app.main import app
from app.models.enums import (
    BillingCycle,
    PaymentGateway as PaymentGatewayEnum,
    SubscriptionStatus,
    SystemRole,
    UserStatus,
)
from app.models.plan import Plan
from app.models.role import Role
from app.models.subscription import Subscription
from app.models.subscription_feature import SubscriptionFeature
from app.models.user import User
from app.models.webhook_endpoint import WebhookEndpoint
from app.schemas.billing import (
    UpgradeOrderRequest,
    UpgradeOrderResponse,
    UpgradeRequest,
    UpgradeVerifyRequest,
)
from app.schemas.webhook import WebhookEndpointCreate
from app.services.billing_service import (
    PaymentGateway,
    RazorpayGateway,
    build_subscription_features,
    rebuild_features_preserving_usage,
    validate_upgrade_eligibility,
)
from app.services.plan_limit_service import FeatureNotEnabledError, TrialExpiredError


# ── Fixtures & Helpers ───────────────────────────────────────────────────────


def _create_mock_user(
    user_id: str = "u_admin",
    org_id: str = "org_test",
    role_name: str = "ADMIN",
) -> User:
    role = MagicMock(spec=Role)
    role.name = role_name
    role.has_permission.return_value = True

    user = MagicMock(spec=User)
    user.id = user_id
    user.organization_id = org_id
    user.email = "admin@acme.com"
    user.role = role
    user.status = UserStatus.ACTIVE
    return user


def _create_mock_plan(
    plan_id: str = "plan_growth",
    name: str = "Growth",
    price_monthly: Decimal = Decimal("2999.00"),
    price_yearly: Decimal = Decimal("29990.00"),
    is_active: bool = True,
    features: dict | None = None,
) -> Plan:
    plan = MagicMock(spec=Plan)
    plan.id = plan_id
    plan.name = name
    plan.price_monthly = price_monthly
    plan.price_yearly = price_yearly
    plan.max_agents = 5
    plan.max_calls_per_month = 5000
    plan.max_minutes_per_month = 10000
    plan.max_contacts = 10000
    plan.max_concurrent_calls = 5
    plan.is_active = is_active
    plan.features = features or {
        "webhooks": True,
        "custom_voices": True,
        "knowledge_bases": 5,
    }
    return plan


def _create_mock_subscription(
    sub_id: str = "sub_1",
    org_id: str = "org_test",
    plan: Plan | None = None,
    status: SubscriptionStatus = SubscriptionStatus.TRIAL,
    billing_cycle: BillingCycle = BillingCycle.MONTHLY,
    features: list[SubscriptionFeature] | None = None,
    metadata_: dict | None = None,
) -> Subscription:
    now = utcnow()
    sub = MagicMock(spec=Subscription)
    sub.id = sub_id
    sub.organization_id = org_id
    sub.plan_id = plan.id if plan else "plan_starter"
    sub.plan = plan
    sub.status = status
    sub.billing_cycle = billing_cycle
    sub.current_period_start = now - timedelta(days=5)
    sub.current_period_end = now + timedelta(days=9)
    sub.payment_gateway = None
    sub.features = features if features is not None else []
    sub.metadata_ = metadata_ or {}
    return sub


@pytest.fixture
def mock_request() -> Request:
    req = MagicMock(spec=Request)
    req.state = MagicMock()
    return req


@pytest.fixture
def mock_gateway() -> PaymentGateway:
    gw = MagicMock(spec=PaymentGateway)
    gw.create_order = AsyncMock(
        return_value={"id": "order_test_123", "amount": 299900, "currency": "INR"}
    )
    gw.verify_payment_signature = MagicMock(return_value=True)
    return gw


# ── 1. Route Registration ───────────────────────────────────────────────────


def test_v1_billing_and_webhook_routes_registered():
    routes: dict[str, set[str]] = {}
    for route in app.routes:
        if hasattr(route, "path") and hasattr(route, "methods"):
            routes.setdefault(route.path, set()).update(route.methods)

    assert "/api/v1/billing/upgrade" in routes
    assert "POST" in routes["api/v1/billing/upgrade" if "api/v1/billing/upgrade" in routes else "/api/v1/billing/upgrade"]
    assert "/api/v1/billing/upgrade/verify" in routes
    assert "/api/v1/webhooks" in routes
    assert "POST" in routes["/api/v1/webhooks"]


# ── 2. Schemas ───────────────────────────────────────────────────────────────


def test_upgrade_schemas_validation():
    req_step1 = UpgradeOrderRequest(plan_id="plan_growth")
    assert req_step1.billing_cycle == BillingCycle.MONTHLY

    req_step2 = UpgradeVerifyRequest(
        plan_id="plan_growth",
        billing_cycle=BillingCycle.YEARLY,
        razorpay_order_id="order_1",
        razorpay_payment_id="pay_1",
        razorpay_signature="sig_1",
    )
    assert req_step2.razorpay_order_id == "order_1"

    order_resp = UpgradeOrderResponse(
        order_id="order_1",
        amount=299900,
        currency="INR",
        key_id="rzp_test_123",
        plan_id="plan_growth",
        plan_name="Growth",
        billing_cycle=BillingCycle.MONTHLY,
    )
    assert order_resp.amount == 299900
    assert order_resp.key_id == "rzp_test_123"


# ── 3. Webhook Guard Tests ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_webhook_guard_success(mock_request):
    current_user = _create_mock_user()
    db = AsyncMock()
    redis = AsyncMock()
    response = Response()

    # Subscription with webhooks feature enabled
    starter_plan = _create_mock_plan(plan_id="plan_starter", name="Starter")
    sub = _create_mock_subscription(org_id=current_user.organization_id, plan=starter_plan)
    feat = MagicMock(spec=SubscriptionFeature)
    feat.feature_key = "webhooks"
    feat.is_enabled = True

    # DB mocks for PlanLimitService queries and endpoint insert
    mock_sub_res = MagicMock()
    mock_sub_res.scalar_one_or_none.return_value = sub
    mock_id_res = MagicMock()
    mock_id_res.scalar_one_or_none.return_value = sub.id
    mock_feat_res = MagicMock()
    mock_feat_res.scalar_one_or_none.return_value = feat

    db.execute = AsyncMock(side_effect=[mock_sub_res, mock_id_res, mock_feat_res])
    db.commit = AsyncMock()

    async def mock_refresh(obj):
        obj.created_at = utcnow()

    db.refresh = AsyncMock(side_effect=mock_refresh)

    payload = WebhookEndpointCreate(
        url="https://example.com/webhook",
        events=["call.completed"],
    )

    result = await register_webhook_endpoint(
        payload=payload,
        current_user=current_user,
        db=db,
        redis=redis,
        request=mock_request,
        response=response,
    )

    assert result.url == "https://example.com/webhook"
    assert "call.completed" in result.events
    assert mock_request.state.audit_action == "webhook.create"


@pytest.mark.asyncio
async def test_webhook_guard_feature_not_enabled(mock_request):
    current_user = _create_mock_user()
    db = AsyncMock()
    redis = AsyncMock()
    response = Response()

    starter_plan = _create_mock_plan(plan_id="plan_starter", name="Starter")
    sub = _create_mock_subscription(org_id=current_user.organization_id, plan=starter_plan)
    feat = MagicMock(spec=SubscriptionFeature)
    feat.feature_key = "webhooks"
    feat.is_enabled = False  # Feature disabled

    mock_sub_res = MagicMock()
    mock_sub_res.scalar_one_or_none.return_value = sub
    mock_id_res = MagicMock()
    mock_id_res.scalar_one_or_none.return_value = sub.id
    mock_feat_res = MagicMock()
    mock_feat_res.scalar_one_or_none.return_value = feat

    db.execute = AsyncMock(side_effect=[mock_sub_res, mock_id_res, mock_feat_res])

    payload = WebhookEndpointCreate(
        url="https://example.com/webhook",
        events=["call.completed"],
    )

    with pytest.raises(FeatureNotEnabledError) as exc_info:
        await register_webhook_endpoint(
            payload=payload,
            current_user=current_user,
            db=db,
            redis=redis,
            request=mock_request,
            response=response,
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "FEATURE_NOT_ENABLED"


@pytest.mark.asyncio
async def test_webhook_guard_trial_expired(mock_request):
    current_user = _create_mock_user()
    db = AsyncMock()
    redis = AsyncMock()
    response = Response()

    starter_plan = _create_mock_plan(plan_id="plan_starter", name="Starter")
    sub = _create_mock_subscription(org_id=current_user.organization_id, plan=starter_plan)
    # Expired trial
    sub.current_period_end = utcnow() - timedelta(days=1)

    mock_sub_res = MagicMock()
    mock_sub_res.scalar_one_or_none.return_value = sub

    db.execute = AsyncMock(return_value=mock_sub_res)

    payload = WebhookEndpointCreate(
        url="https://example.com/webhook",
        events=["call.completed"],
    )

    with pytest.raises(TrialExpiredError) as exc_info:
        await register_webhook_endpoint(
            payload=payload,
            current_user=current_user,
            db=db,
            redis=redis,
            request=mock_request,
            response=response,
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "TRIAL_EXPIRED"


# ── 4. Step 1 (Create Order) Tests ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_upgrade_step1_create_order_success(mock_request, mock_gateway):
    current_user = _create_mock_user()
    db = AsyncMock()

    growth_plan = _create_mock_plan(
        plan_id="plan_growth",
        name="Growth",
        price_monthly=Decimal("2999.00"),
        price_yearly=Decimal("29990.00"),
    )
    starter_plan = _create_mock_plan(plan_id="plan_starter", name="Starter")
    sub = _create_mock_subscription(org_id=current_user.organization_id, plan=starter_plan)

    # 1st query: Plan lookup
    mock_plan_res = MagicMock()
    mock_plan_res.scalar_one_or_none.return_value = growth_plan
    # 2nd query: Subscription lookup
    mock_sub_res = MagicMock()
    mock_sub_res.scalar_one_or_none.return_value = sub

    db.execute = AsyncMock(side_effect=[mock_plan_res, mock_sub_res])

    payload = UpgradeRequest(plan_id="plan_growth", billing_cycle=BillingCycle.MONTHLY)

    with patch.object(settings, "RAZORPAY_KEY_ID", "rzp_test_key123"):
        result = await upgrade_subscription(
            payload=payload,
            current_user=current_user,
            db=db,
            request=mock_request,
            gateway=mock_gateway,
        )

    assert isinstance(result, UpgradeOrderResponse)
    assert result.order_id == "order_test_123"
    assert result.amount == 299900  # 2999.00 * 100 paise
    assert result.currency == "INR"
    assert result.key_id == "rzp_test_key123"
    assert result.plan_id == "plan_growth"
    assert result.plan_name == "Growth"

    mock_gateway.create_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_upgrade_step1_plan_not_found(mock_request, mock_gateway):
    current_user = _create_mock_user()
    db = AsyncMock()

    mock_plan_res = MagicMock()
    mock_plan_res.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=mock_plan_res)

    payload = UpgradeRequest(plan_id="plan_nonexistent")

    with pytest.raises(NotFoundError):
        await upgrade_subscription(
            payload=payload,
            current_user=current_user,
            db=db,
            request=mock_request,
            gateway=mock_gateway,
        )


@pytest.mark.asyncio
async def test_upgrade_step1_inactive_plan_rejected(mock_request, mock_gateway):
    current_user = _create_mock_user()
    db = AsyncMock()

    inactive_plan = _create_mock_plan(is_active=False)
    sub = _create_mock_subscription()

    mock_plan_res = MagicMock()
    mock_plan_res.scalar_one_or_none.return_value = inactive_plan
    mock_sub_res = MagicMock()
    mock_sub_res.scalar_one_or_none.return_value = sub

    db.execute = AsyncMock(side_effect=[mock_plan_res, mock_sub_res])

    payload = UpgradeRequest(plan_id="plan_growth")

    with pytest.raises(AppError) as exc_info:
        await upgrade_subscription(
            payload=payload,
            current_user=current_user,
            db=db,
            request=mock_request,
            gateway=mock_gateway,
        )
    assert exc_info.value.code == "PLAN_INACTIVE"


# ── 5. Step 2 (Signature Verification & Activation) Tests ────────────────────


@pytest.mark.asyncio
async def test_upgrade_step2_invalid_signature_rejected_before_db_write(mock_request):
    current_user = _create_mock_user()
    db = AsyncMock()

    gateway = MagicMock(spec=PaymentGateway)
    gateway.verify_payment_signature = MagicMock(return_value=False)  # Signature mismatch!

    payload = UpgradeRequest(
        plan_id="plan_growth",
        billing_cycle=BillingCycle.MONTHLY,
        razorpay_order_id="order_123",
        razorpay_payment_id="pay_456",
        razorpay_signature="invalid_signature",
    )

    with pytest.raises(AppError) as exc_info:
        await upgrade_subscription(
            payload=payload,
            current_user=current_user,
            db=db,
            request=mock_request,
            gateway=gateway,
        )

    assert exc_info.value.code == "PAYMENT_VERIFICATION_FAILED"
    assert exc_info.value.status_code == 400
    # Crucial: DB execute / commit was NEVER called
    db.execute.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_upgrade_step2_same_plan_and_downgrade_rejected(mock_request, mock_gateway):
    current_user = _create_mock_user()
    db = AsyncMock()

    growth_plan = _create_mock_plan(
        plan_id="plan_growth",
        name="Growth",
        price_monthly=Decimal("2999.00"),
        price_yearly=Decimal("29990.00"),
    )
    starter_plan = _create_mock_plan(
        plan_id="plan_starter",
        name="Starter",
        price_monthly=Decimal("999.00"),
        price_yearly=Decimal("9990.00"),
    )

    # 1. Same active plan conflict
    sub_active_growth = _create_mock_subscription(
        org_id=current_user.organization_id,
        plan=growth_plan,
        status=SubscriptionStatus.ACTIVE,
        billing_cycle=BillingCycle.MONTHLY,
    )

    mock_plan_res = MagicMock()
    mock_plan_res.scalar_one_or_none.return_value = growth_plan
    mock_sub_res = MagicMock()
    mock_sub_res.scalar_one_or_none.return_value = sub_active_growth

    db.execute = AsyncMock(side_effect=[mock_plan_res, mock_sub_res])

    payload_same = UpgradeRequest(
        plan_id="plan_growth",
        billing_cycle=BillingCycle.MONTHLY,
        razorpay_order_id="order_1",
        razorpay_payment_id="pay_1",
        razorpay_signature="sig_valid",
    )

    with pytest.raises(ConflictError):
        await upgrade_subscription(
            payload=payload_same,
            current_user=current_user,
            db=db,
            request=mock_request,
            gateway=mock_gateway,
        )

    # 2. Downgrade conflict (Growth active trying to downgrade to Starter)
    mock_plan_starter_res = MagicMock()
    mock_plan_starter_res.scalar_one_or_none.return_value = starter_plan
    mock_sub_growth_res = MagicMock()
    mock_sub_growth_res.scalar_one_or_none.return_value = sub_active_growth

    db.execute = AsyncMock(side_effect=[mock_plan_starter_res, mock_sub_growth_res])

    payload_downgrade = UpgradeRequest(
        plan_id="plan_starter",
        billing_cycle=BillingCycle.MONTHLY,
        razorpay_order_id="order_2",
        razorpay_payment_id="pay_2",
        razorpay_signature="sig_valid",
    )

    with pytest.raises(ConflictError):
        await upgrade_subscription(
            payload=payload_downgrade,
            current_user=current_user,
            db=db,
            request=mock_request,
            gateway=mock_gateway,
        )


@pytest.mark.asyncio
async def test_upgrade_step2_idempotency_returns_existing(mock_request, mock_gateway):
    current_user = _create_mock_user()
    db = AsyncMock()

    growth_plan = _create_mock_plan(plan_id="plan_growth", name="Growth")
    sub = _create_mock_subscription(
        org_id=current_user.organization_id,
        plan=growth_plan,
        status=SubscriptionStatus.ACTIVE,
        metadata_={"razorpay_payment_id": "pay_already_processed"},
    )

    mock_plan_res = MagicMock()
    mock_plan_res.scalar_one_or_none.return_value = growth_plan
    mock_sub_res = MagicMock()
    mock_sub_res.scalar_one_or_none.return_value = sub

    db.execute = AsyncMock(side_effect=[mock_plan_res, mock_sub_res])
    db.commit = AsyncMock()

    payload = UpgradeRequest(
        plan_id="plan_growth",
        billing_cycle=BillingCycle.MONTHLY,
        razorpay_order_id="order_1",
        razorpay_payment_id="pay_already_processed",
        razorpay_signature="sig_valid",
    )

    result = await upgrade_subscription(
        payload=payload,
        current_user=current_user,
        db=db,
        request=mock_request,
        gateway=mock_gateway,
    )

    # Returns current subscription, commit NOT called again
    assert result.id == sub.id
    assert result.status == SubscriptionStatus.ACTIVE
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_upgrade_step2_success_preserves_usage_and_commits(mock_request, mock_gateway):
    current_user = _create_mock_user()
    db = AsyncMock()

    # Target plan features
    growth_plan = _create_mock_plan(
        plan_id="plan_growth",
        name="Growth",
        features={"webhooks": True, "knowledge_bases": 10},
    )

    # Current subscription with existing feature having used_value = 42
    old_feat = MagicMock(spec=SubscriptionFeature)
    old_feat.feature_key = "knowledge_bases"
    old_feat.feature_name = "Knowledge Bases"
    old_feat.is_enabled = True
    old_feat.limit_value = 3
    old_feat.used_value = 42
    old_feat.metadata_ = None

    starter_plan = _create_mock_plan(plan_id="plan_starter", name="Starter")
    sub = _create_mock_subscription(
        org_id=current_user.organization_id,
        plan=starter_plan,
        status=SubscriptionStatus.TRIAL,
        features=[old_feat],
    )

    mock_plan_res = MagicMock()
    mock_plan_res.scalar_one_or_none.return_value = growth_plan
    mock_sub_res = MagicMock()
    mock_sub_res.scalar_one_or_none.return_value = sub

    db.execute = AsyncMock(side_effect=[mock_plan_res, mock_sub_res])
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    payload = UpgradeRequest(
        plan_id="plan_growth",
        billing_cycle=BillingCycle.YEARLY,
        razorpay_order_id="order_999",
        razorpay_payment_id="pay_999",
        razorpay_signature="sig_999",
    )

    result = await upgrade_subscription(
        payload=payload,
        current_user=current_user,
        db=db,
        request=mock_request,
        gateway=mock_gateway,
    )

    # Subscription updated
    assert sub.status == SubscriptionStatus.ACTIVE
    assert sub.plan_id == "plan_growth"
    assert sub.billing_cycle == BillingCycle.YEARLY
    assert sub.payment_gateway == PaymentGatewayEnum.RAZORPAY
    assert sub.metadata_["razorpay_payment_id"] == "pay_999"
    assert sub.metadata_["razorpay_order_id"] == "order_999"

    # Feature usage preserved!
    kb_feat = next(f for f in sub.features if f.feature_key == "knowledge_bases")
    assert kb_feat.limit_value == 10
    assert kb_feat.used_value == 42

    # Audit stamped
    assert mock_request.state.audit_action == "billing.upgrade"
    assert mock_request.state.audit_resource == ("subscription", sub.id)
    assert mock_request.state.audit_changes["plan_id"]["new"] == "plan_growth"

    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_upgrade_verify_explicit_endpoint(mock_request, mock_gateway):
    current_user = _create_mock_user()
    db = AsyncMock()

    growth_plan = _create_mock_plan(plan_id="plan_growth", name="Growth")
    starter_plan = _create_mock_plan(plan_id="plan_starter", name="Starter")
    sub = _create_mock_subscription(org_id=current_user.organization_id, plan=starter_plan)

    mock_plan_res = MagicMock()
    mock_plan_res.scalar_one_or_none.return_value = growth_plan
    mock_sub_res = MagicMock()
    mock_sub_res.scalar_one_or_none.return_value = sub

    db.execute = AsyncMock(side_effect=[mock_plan_res, mock_sub_res])
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    payload = UpgradeVerifyRequest(
        plan_id="plan_growth",
        billing_cycle=BillingCycle.MONTHLY,
        razorpay_order_id="order_exp",
        razorpay_payment_id="pay_exp",
        razorpay_signature="sig_exp",
    )

    result = await verify_upgrade(
        payload=payload,
        current_user=current_user,
        db=db,
        request=mock_request,
        gateway=mock_gateway,
    )

    assert result.status == SubscriptionStatus.ACTIVE
    assert sub.metadata_["razorpay_payment_id"] == "pay_exp"


# ── 6. Razorpay Gateway Unit Tests ──────────────────────────────────────────


def test_razorpay_gateway_signature_verification():
    secret = "rzp_secret_key_12345"
    gateway = RazorpayGateway(key_id="rzp_id_123", key_secret=secret)

    order_id = "order_abc123"
    payment_id = "pay_def456"
    msg = f"{order_id}|{payment_id}".encode("utf-8")
    valid_signature = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    # Valid signature returns True
    assert gateway.verify_payment_signature(order_id, payment_id, valid_signature) is True

    # Tampered signature returns False
    assert gateway.verify_payment_signature(order_id, payment_id, "tampered_sig") is False

    # Mismatched IDs return False
    assert gateway.verify_payment_signature("different_order", payment_id, valid_signature) is False

    # Missing parameters return False
    assert gateway.verify_payment_signature("", payment_id, valid_signature) is False
