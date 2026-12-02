"""Tests for Super Admin Plans and Subscriptions management (Module 2)."""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.api.platform.plans import (
    PlanCreateRequest,
    PlanResponse,
    PlanUpdateRequest,
    create_plan,
    list_plans,
    update_plan,
)
from app.api.platform.subscriptions import (
    FeatureOverrideItem,
    SubscriptionAdminOverrideRequest,
    admin_override_subscription,
    get_subscription,
)
from app.core.exceptions import AppError, ConflictError, NotFoundError
from app.core.ids import new_id
from app.main import app
from app.models.enums import BillingCycle, PaymentGateway, PlatformRole, SubscriptionStatus
from app.models.plan import Plan
from app.models.platform_user import PlatformUser
from app.models.subscription import Subscription
from app.models.subscription_feature import SubscriptionFeature


# ── Fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture
def mock_admin() -> PlatformUser:
    admin = MagicMock(spec=PlatformUser)
    admin.id = new_id()
    admin.email = "admin@vocai.ai"
    admin.platform_role = PlatformRole.SUPER_ADMIN
    return admin


@pytest.fixture
def mock_request() -> Request:
    req = MagicMock(spec=Request)
    req.headers = {"x-forwarded-for": "10.0.0.1"}
    req.client = MagicMock(host="127.0.0.1")
    return req


def _create_mock_plan(
    plan_id: str = "plan_1",
    name: str = "Growth",
    price_monthly: Decimal = Decimal("4999.00"),
    price_yearly: Decimal = Decimal("49990.00"),
    max_agents: int = 5,
    max_calls: int = 1000,
    max_minutes: int = 3000,
    max_contacts: int = 5000,
    max_concurrent: int = 3,
    features: dict | None = None,
    is_active: bool = True,
) -> Plan:
    plan = MagicMock(spec=Plan)
    plan.id = plan_id
    plan.name = name
    plan.price_monthly = price_monthly
    plan.price_yearly = price_yearly
    plan.max_agents = max_agents
    plan.max_calls_per_month = max_calls
    plan.max_minutes_per_month = max_minutes
    plan.max_contacts = max_contacts
    plan.max_concurrent_calls = max_concurrent
    plan.features = features or {"api_access": True, "webhooks": True}
    plan.is_active = is_active
    plan.created_at = datetime.now(timezone.utc)
    return plan


def _create_mock_sub(
    sub_id: str = "sub_1",
    org_id: str = "org_1",
    plan_id: str = "plan_1",
    status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
) -> Subscription:
    sub = MagicMock(spec=Subscription)
    sub.id = sub_id
    sub.organization_id = org_id
    sub.plan_id = plan_id
    sub.status = status
    sub.billing_cycle = BillingCycle.MONTHLY
    sub.current_period_start = datetime(2026, 9, 1, 0, 0, 0)
    sub.current_period_end = datetime(2026, 10, 1, 0, 0, 0)
    sub.payment_gateway = PaymentGateway.RAZORPAY
    sub.gateway_subscription_id = "sub_razor_123"
    sub.admin_notes = "Standard enterprise account"
    sub.managed_by_admin_id = None
    sub.metadata_ = {}
    sub.created_at = datetime(2026, 9, 1, 0, 0, 0)
    sub.updated_at = datetime(2026, 9, 1, 0, 0, 0)

    # Features
    feat1 = MagicMock(spec=SubscriptionFeature)
    feat1.id = "sf_1"
    feat1.feature_key = "api_access"
    feat1.feature_name = "Api Access"
    feat1.is_enabled = True
    feat1.limit_value = None
    feat1.used_value = 0
    feat1.metadata_ = None

    sub.features = [feat1]
    sub.plan = None
    return sub


# ── 1. Schema Validation Tests ───────────────────────────────────────────────


def test_plan_create_schema_valid():
    req = PlanCreateRequest(
        name="Enterprise Pro",
        price_monthly=Decimal("9999.00"),
        price_yearly=Decimal("99990.00"),
        max_agents=20,
        max_concurrent_calls=10,
        features={"webhooks": True, "api_access": True},
    )
    assert req.name == "Enterprise Pro"
    assert req.max_agents == 20
    assert req.max_concurrent_calls == 10


def test_plan_create_schema_rejects_negative_price():
    with pytest.raises(ValidationError):
        PlanCreateRequest(
            name="Free",
            price_monthly=Decimal("-10.00"),
            price_yearly=Decimal("0.00"),
        )


def test_plan_create_schema_rejects_zero_concurrency():
    with pytest.raises(ValidationError):
        PlanCreateRequest(
            name="Broken Plan",
            price_monthly=Decimal("100.00"),
            price_yearly=Decimal("1000.00"),
            max_concurrent_calls=0,  # Must be >= 1
        )


def test_plan_create_schema_forbids_extra():
    with pytest.raises(ValidationError):
        PlanCreateRequest(
            name="Valid",
            price_monthly=Decimal("10.00"),
            price_yearly=Decimal("100.00"),
            unexpected_field="disallowed",
        )


def test_subscription_admin_override_schema():
    req = SubscriptionAdminOverrideRequest(
        status=SubscriptionStatus.ACTIVE,
        admin_notes="Upgraded manually by sales team",
        custom_limits={"max_agents": 25},
        features=[
            FeatureOverrideItem(feature_key="custom_voices", is_enabled=True, limit_value=10)
        ],
    )
    assert req.status == SubscriptionStatus.ACTIVE
    assert req.custom_limits["max_agents"] == 25
    assert len(req.features) == 1
    assert req.features[0].feature_key == "custom_voices"


# ── 2. Route Registration Verification ──────────────────────────────────────


def test_plans_and_subscriptions_routes_registered():
    routes: dict[str, set[str]] = {}
    for route in app.routes:
        if hasattr(route, "path") and hasattr(route, "methods"):
            routes.setdefault(route.path, set()).update(route.methods)

    assert "/api/platform/plans" in routes
    assert "GET" in routes["/api/platform/plans"]
    assert "POST" in routes["/api/platform/plans"]

    assert "/api/platform/plans/{id}" in routes
    assert "PUT" in routes["/api/platform/plans/{id}"]
    # No DELETE endpoint as per updated rules
    assert "DELETE" not in routes.get("/api/platform/plans/{id}", set())

    assert "/api/platform/subscriptions/{id}" in routes
    assert "GET" in routes["/api/platform/subscriptions/{id}"]

    assert "/api/platform/subscriptions/{id}/admin-override" in routes
    assert "PATCH" in routes["/api/platform/subscriptions/{id}/admin-override"]


# ── 3. Plan Endpoints Logic Tests ───────────────────────────────────────────


async def test_list_plans(mock_admin):
    db = AsyncMock()
    plan1 = _create_mock_plan(plan_id="p1", name="Starter")
    plan2 = _create_mock_plan(plan_id="p2", name="Growth")

    plans_result = MagicMock()
    plans_result.scalars.return_value.all.return_value = [plan1, plan2]

    counts_result = MagicMock()
    counts_result.all.return_value = [("p1", 5), ("p2", 12)]

    db.execute.side_effect = [plans_result, counts_result]

    resp = await list_plans(db=db)
    assert len(resp) == 2
    assert resp[0].name == "Starter"
    assert resp[0].subscribers_count == 5
    assert resp[1].name == "Growth"
    assert resp[1].subscribers_count == 12


async def test_create_plan_duplicate_name_conflict(mock_admin, mock_request):
    db = AsyncMock()
    existing_plan = _create_mock_plan(name="Growth")
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = existing_plan
    db.execute.return_value = existing_result

    payload = PlanCreateRequest(
        name="growth",  # Case-insensitive duplicate
        price_monthly=Decimal("5000"),
        price_yearly=Decimal("50000"),
    )
    with pytest.raises(ConflictError) as exc_info:
        await create_plan(payload=payload, request=mock_request, db=db, admin=mock_admin)
    assert exc_info.value.code == "PLAN_NAME_EXISTS"


async def test_create_plan_success(mock_admin, mock_request):
    db = AsyncMock()
    db.add = MagicMock()
    existing_result = MagicMock()
    existing_result.scalar_one_or_none.return_value = None
    db.execute.return_value = existing_result

    payload = PlanCreateRequest(
        name="Enterprise",
        price_monthly=Decimal("15000.00"),
        price_yearly=Decimal("150000.00"),
        max_agents=50,
        max_concurrent_calls=25,
        features={"webhooks": True},
    )

    resp = await create_plan(payload=payload, request=mock_request, db=db, admin=mock_admin)
    assert resp.name == "Enterprise"
    assert resp.max_agents == 50
    db.commit.assert_awaited_once()
    assert db.add.called
    audit = [call[0][0] for call in db.add.call_args_list if hasattr(call[0][0], "action") and call[0][0].action == "plan.create"]
    assert len(audit) == 1
    assert audit[0].details["name"] == "Enterprise"


async def test_update_plan_not_found(mock_admin, mock_request):
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute.return_value = result

    payload = PlanUpdateRequest(price_monthly=Decimal("6000"))
    with pytest.raises(NotFoundError) as exc_info:
        await update_plan(id="plan_none", payload=payload, request=mock_request, db=db, admin=mock_admin)
    assert exc_info.value.code == "PLAN_NOT_FOUND"


async def test_update_plan_deactivate_via_is_active(mock_admin, mock_request):
    plan = _create_mock_plan(is_active=True)
    db = AsyncMock()
    db.add = MagicMock()

    plan_result = MagicMock()
    plan_result.scalar_one_or_none.return_value = plan
    count_result = MagicMock()
    count_result.scalar.return_value = 5
    db.execute.side_effect = [plan_result, count_result]

    payload = PlanUpdateRequest(is_active=False)
    resp = await update_plan(id=plan.id, payload=payload, request=mock_request, db=db, admin=mock_admin)

    assert plan.is_active is False
    assert resp.is_active is False
    db.commit.assert_awaited_once()


async def test_update_plan_without_apply_to_existing_does_not_sync_subscribers(mock_admin, mock_request):
    plan = _create_mock_plan(max_agents=5, features={"api_access": True})

    db = AsyncMock()
    db.add = MagicMock()
    db.delete = AsyncMock()

    plan_result = MagicMock()
    plan_result.scalar_one_or_none.return_value = plan
    count_result = MagicMock()
    count_result.scalar.return_value = 5  # Has existing subscribers
    db.execute.side_effect = [plan_result, count_result]

    payload = PlanUpdateRequest(
        max_agents=8,
        features={"api_access": True, "custom_voices": True},
        apply_to_existing=False,
    )

    resp = await update_plan(id=plan.id, payload=payload, request=mock_request, db=db, admin=mock_admin)
    assert plan.max_agents == 8
    # No subscriber features deleted/synced
    assert not db.delete.called
    db.commit.assert_awaited_once()


async def test_update_plan_success_with_apply_to_existing(mock_admin, mock_request):
    plan = _create_mock_plan(max_agents=5, features={"api_access": True})
    sub = _create_mock_sub(plan_id=plan.id)

    db = AsyncMock()
    db.add = MagicMock()
    db.delete = AsyncMock()

    plan_result = MagicMock()
    plan_result.scalar_one_or_none.return_value = plan
    count_result = MagicMock()
    count_result.scalar.return_value = 1

    subs_result = MagicMock()
    subs_result.scalars.return_value.all.return_value = [sub]

    db.execute.side_effect = [plan_result, count_result, subs_result]

    payload = PlanUpdateRequest(
        max_agents=10,
        features={"api_access": True, "custom_voices": True},
        apply_to_existing=True,
    )

    resp = await update_plan(id=plan.id, payload=payload, request=mock_request, db=db, admin=mock_admin)
    assert plan.max_agents == 10
    db.commit.assert_awaited_once()
    assert db.add.called
    audit = [call[0][0] for call in db.add.call_args_list if hasattr(call[0][0], "action") and call[0][0].action == "plan.update"]
    assert len(audit) == 1
    assert audit[0].details["apply_to_existing"] is True
    assert "max_agents" in audit[0].details["changes"]


# ── 4. Subscription Admin Override Tests ────────────────────────────────────


async def test_get_subscription_not_found():
    db = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = None
    db.execute.return_value = res

    with pytest.raises(NotFoundError) as exc_info:
        await get_subscription(id="sub_missing", db=db)
    assert exc_info.value.code == "SUBSCRIPTION_NOT_FOUND"


async def test_get_subscription_success():
    sub = _create_mock_sub()
    db = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = sub
    db.execute.return_value = res

    resp = await get_subscription(id=sub.id, db=db)
    assert resp.id == sub.id
    assert resp.status == SubscriptionStatus.ACTIVE
    assert len(resp.features) == 1
    assert resp.features[0].feature_key == "api_access"


async def test_admin_override_invalid_period(mock_admin, mock_request):
    sub = _create_mock_sub()
    db = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = sub
    db.execute.return_value = res

    # Attempt to set current_period_end prior to current_period_start
    invalid_end = datetime(2026, 8, 1, 0, 0, 0)
    payload = SubscriptionAdminOverrideRequest(current_period_end=invalid_end)

    with pytest.raises(AppError) as exc_info:
        await admin_override_subscription(id=sub.id, payload=payload, request=mock_request, db=db, admin=mock_admin)
    assert exc_info.value.code == "INVALID_PERIOD"


async def test_admin_override_success_with_auditing(mock_admin, mock_request):
    sub = _create_mock_sub()
    db = AsyncMock()
    db.add = MagicMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = sub
    db.execute.return_value = res

    new_end = datetime(2026, 12, 31, 23, 59, 59)
    payload = SubscriptionAdminOverrideRequest(
        current_period_end=new_end,
        status=SubscriptionStatus.ACTIVE,
        admin_notes="VIP custom extension granted",
        custom_limits={"max_agents": 25, "max_concurrent_calls": 12},
        features=[
            # Update existing feature
            FeatureOverrideItem(feature_key="api_access", is_enabled=True, limit_value=1000),
            # Add new feature override
            FeatureOverrideItem(feature_key="webhooks", is_enabled=True, limit_value=-1),
        ],
    )

    resp = await admin_override_subscription(id=sub.id, payload=payload, request=mock_request, db=db, admin=mock_admin)

    assert sub.current_period_end == new_end
    assert sub.admin_notes == "VIP custom extension granted"
    assert sub.managed_by_admin_id == mock_admin.id
    assert sub.metadata_["custom_limits"]["max_agents"] == 25

    db.commit.assert_awaited_once()
    assert db.add.called
    audit = [call[0][0] for call in db.add.call_args_list if hasattr(call[0][0], "action") and call[0][0].action == "subscription.admin_override"]
    assert len(audit) == 1
    details = audit[0].details
    assert details["subscription_id"] == sub.id
    assert "current_period_end" in details["changes"]
    assert "admin_notes" in details["changes"]
    assert "custom_limits" in details["changes"]
    assert "features" in details["changes"]
    assert details["changes"]["features"]["api_access"]["new"]["limit_value"] == 1000
    assert details["changes"]["features"]["webhooks"]["old"] is None
