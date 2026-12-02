"""Tests for Super Admin Organization management endpoints and schemas (Module 1)."""

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.api.platform.organizations import (
    activate_organization,
    get_organization,
    list_organizations,
    suspend_organization,
)
from app.core.exceptions import ConflictError, NotFoundError
from app.core.ids import new_id
from app.main import app
from app.models.enums import (
    BillingCycle,
    OrganizationStatus,
    PaymentGateway,
    PlatformRole,
    SubscriptionStatus,
)
from app.models.organization import Organization
from app.models.plan import Plan
from app.models.platform_user import PlatformUser
from app.models.subscription import Subscription
from app.models.usage_record import UsageRecord
from app.schemas.platform import (
    OrganizationDetail,
    OrganizationListItem,
    OrganizationSuspendRequest,
    PlatformPage,
    SubscriptionSummary,
    UsageSummary,
)


# ── 1. Schema Validation Tests ───────────────────────────────────────────────


def test_suspend_request_schema_valid():
    req = OrganizationSuspendRequest(reason="Violated Terms of Service")
    assert req.reason == "Violated Terms of Service"


def test_suspend_request_schema_rejects_empty_reason():
    with pytest.raises(ValidationError):
        OrganizationSuspendRequest(reason="")


def test_suspend_request_schema_forbids_extra_fields():
    with pytest.raises(ValidationError):
        OrganizationSuspendRequest(reason="Valid reason", extra_field="not allowed")


def test_subscription_summary_schema():
    sub = SubscriptionSummary(
        id="sub_123",
        plan_id="plan_abc",
        plan_name="Growth",
        status=SubscriptionStatus.ACTIVE,
        billing_cycle=BillingCycle.MONTHLY,
        current_period_start=datetime.now(timezone.utc),
        current_period_end=datetime.now(timezone.utc),
        payment_gateway=PaymentGateway.RAZORPAY,
        admin_notes="Custom enterprise tier",
    )
    assert sub.id == "sub_123"
    assert sub.plan_name == "Growth"
    assert sub.payment_gateway == PaymentGateway.RAZORPAY


def test_usage_summary_schema_defaults():
    usage = UsageSummary(period_month="2026-09")
    assert usage.total_calls == 0
    assert usage.total_minutes == 0.0
    assert usage.groq_cost_usd == Decimal("0")


def test_platform_page_schema():
    item = OrganizationListItem(
        id="org_1",
        name="Acme Corp",
        slug="acme-corp",
        timezone="Asia/Kolkata",
        status=OrganizationStatus.ACTIVE,
        created_at=datetime.now(timezone.utc),
        plan_name="Growth",
        subscription_status=SubscriptionStatus.ACTIVE,
    )
    resp = PlatformPage[OrganizationListItem](
        items=[item],
        total=1,
        limit=20,
        offset=0,
    )
    assert len(resp.items) == 1
    assert resp.total == 1
    assert resp.limit == 20
    assert resp.offset == 0


# ── 2. Route Registration Verification ──────────────────────────────────────


def test_platform_organization_routes_registered():
    routes: dict[str, set[str]] = {}
    for route in app.routes:
        if hasattr(route, "path") and hasattr(route, "methods"):
            routes.setdefault(route.path, set()).update(route.methods)

    assert "/api/platform/organizations" in routes
    assert "GET" in routes["/api/platform/organizations"]

    assert "/api/platform/organizations/{id}" in routes
    assert "GET" in routes["/api/platform/organizations/{id}"]

    assert "/api/platform/organizations/{id}/suspend" in routes
    assert "PATCH" in routes["/api/platform/organizations/{id}/suspend"]

    assert "/api/platform/organizations/{id}/activate" in routes
    assert "PATCH" in routes["/api/platform/organizations/{id}/activate"]


# ── 3. Endpoint Logic Unit Tests ─────────────────────────────────────────────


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
    req.headers = {"x-forwarded-for": "192.168.1.1"}
    req.client = MagicMock(host="127.0.0.1")
    return req


def _create_mock_org(
    org_id: str = "org_test",
    status: OrganizationStatus = OrganizationStatus.ACTIVE,
    sub_status: SubscriptionStatus | None = None,
) -> Organization:
    org = MagicMock(spec=Organization)
    org.id = org_id
    org.name = "Test Enterprise"
    org.slug = "test-enterprise"
    org.logo_url = None
    org.timezone = "Asia/Kolkata"
    org.status = status
    org.created_at = datetime.now(timezone.utc)
    org.updated_at = datetime.now(timezone.utc)
    if sub_status:
        sub = MagicMock(spec=Subscription)
        sub.id = "sub_test"
        sub.status = sub_status
        sub.plan_id = "plan_1"
        sub.plan = None
        sub.billing_cycle = BillingCycle.MONTHLY
        sub.current_period_start = datetime.now(timezone.utc)
        sub.current_period_end = datetime.now(timezone.utc)
        sub.payment_gateway = None
        sub.admin_notes = None
        org.subscription = sub
    else:
        org.subscription = None
    return org


async def test_suspend_organization_not_found(mock_admin, mock_request):
    db = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    db.execute.return_value = mock_result

    payload = OrganizationSuspendRequest(reason="Non-payment")
    with pytest.raises(NotFoundError) as exc_info:
        await suspend_organization(
            id="org_missing",
            payload=payload,
            request=mock_request,
            db=db,
            admin=mock_admin,
        )
    assert exc_info.value.code == "ORGANIZATION_NOT_FOUND"


async def test_suspend_organization_already_suspended(mock_admin, mock_request):
    org = _create_mock_org(status=OrganizationStatus.SUSPENDED)
    db = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = org
    db.execute.return_value = mock_result

    payload = OrganizationSuspendRequest(reason="Another suspension")
    with pytest.raises(ConflictError) as exc_info:
        await suspend_organization(
            id=org.id,
            payload=payload,
            request=mock_request,
            db=db,
            admin=mock_admin,
        )
    assert exc_info.value.code == "ORGANIZATION_ALREADY_SUSPENDED"


async def test_suspend_organization_invalid_transition_from_cancelled(mock_admin, mock_request):
    org = _create_mock_org(status=OrganizationStatus.CANCELLED)
    db = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = org
    db.execute.return_value = mock_result

    payload = OrganizationSuspendRequest(reason="Suspension attempted")
    with pytest.raises(ConflictError) as exc_info:
        await suspend_organization(
            id=org.id,
            payload=payload,
            request=mock_request,
            db=db,
            admin=mock_admin,
        )
    assert exc_info.value.code == "INVALID_STATUS_TRANSITION"


async def test_suspend_organization_success_from_active(mock_admin, mock_request):
    org = _create_mock_org(status=OrganizationStatus.ACTIVE)
    db = AsyncMock()
    db.add = MagicMock()
    org_result = MagicMock()
    org_result.scalar_one_or_none.return_value = org
    usage_result = MagicMock()
    usage_result.scalar_one_or_none.return_value = None
    db.execute.side_effect = [org_result, usage_result]

    payload = OrganizationSuspendRequest(reason="Abuse of platform resources")
    resp = await suspend_organization(
        id=org.id,
        payload=payload,
        request=mock_request,
        db=db,
        admin=mock_admin,
    )

    assert org.status == OrganizationStatus.SUSPENDED
    assert resp.status == OrganizationStatus.SUSPENDED
    db.commit.assert_awaited_once()
    db.refresh.assert_awaited_once_with(org)
    assert db.add.called
    audit_entry = db.add.call_args[0][0]
    assert audit_entry.action == "organization.suspend"
    assert audit_entry.target_org_id == org.id
    assert audit_entry.details["reason"] == "Abuse of platform resources"
    assert audit_entry.details["previous_status"] == OrganizationStatus.ACTIVE.value


async def test_suspend_organization_success_from_trial(mock_admin, mock_request):
    org = _create_mock_org(status=OrganizationStatus.TRIAL)
    db = AsyncMock()
    db.add = MagicMock()
    org_result = MagicMock()
    org_result.scalar_one_or_none.return_value = org
    usage_result = MagicMock()
    usage_result.scalar_one_or_none.return_value = None
    db.execute.side_effect = [org_result, usage_result]

    payload = OrganizationSuspendRequest(reason="Trial fraud")
    resp = await suspend_organization(
        id=org.id,
        payload=payload,
        request=mock_request,
        db=db,
        admin=mock_admin,
    )

    assert org.status == OrganizationStatus.SUSPENDED
    assert resp.status == OrganizationStatus.SUSPENDED
    assert db.add.call_args[0][0].details["previous_status"] == OrganizationStatus.TRIAL.value


async def test_activate_organization_not_found(mock_admin, mock_request):
    db = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    db.execute.return_value = mock_result

    with pytest.raises(NotFoundError) as exc_info:
        await activate_organization(
            id="org_missing",
            request=mock_request,
            db=db,
            admin=mock_admin,
        )
    assert exc_info.value.code == "ORGANIZATION_NOT_FOUND"


async def test_activate_organization_already_active(mock_admin, mock_request):
    org = _create_mock_org(status=OrganizationStatus.ACTIVE)
    db = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = org
    db.execute.return_value = mock_result

    with pytest.raises(ConflictError) as exc_info:
        await activate_organization(
            id=org.id,
            request=mock_request,
            db=db,
            admin=mock_admin,
        )
    assert exc_info.value.code == "ORGANIZATION_ALREADY_ACTIVE"


async def test_activate_organization_only_from_suspended(mock_admin, mock_request):
    org = _create_mock_org(status=OrganizationStatus.TRIAL)
    db = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = org
    db.execute.return_value = mock_result

    with pytest.raises(ConflictError) as exc_info:
        await activate_organization(
            id=org.id,
            request=mock_request,
            db=db,
            admin=mock_admin,
        )
    assert exc_info.value.code == "INVALID_STATUS_TRANSITION"


async def test_activate_restores_to_trial_if_subscription_is_trial(mock_admin, mock_request):
    org = _create_mock_org(status=OrganizationStatus.SUSPENDED, sub_status=SubscriptionStatus.TRIAL)
    db = AsyncMock()
    db.add = MagicMock()
    org_result = MagicMock()
    org_result.scalar_one_or_none.return_value = org
    usage_result = MagicMock()
    usage_result.scalar_one_or_none.return_value = None
    db.execute.side_effect = [org_result, usage_result]

    resp = await activate_organization(
        id=org.id,
        request=mock_request,
        db=db,
        admin=mock_admin,
    )

    assert org.status == OrganizationStatus.TRIAL
    assert resp.status == OrganizationStatus.TRIAL
    assert db.add.call_args[0][0].details["restored_status"] == OrganizationStatus.TRIAL.value


async def test_activate_restores_to_active_if_subscription_not_trial(mock_admin, mock_request):
    org = _create_mock_org(status=OrganizationStatus.SUSPENDED, sub_status=SubscriptionStatus.ACTIVE)
    db = AsyncMock()
    db.add = MagicMock()
    org_result = MagicMock()
    org_result.scalar_one_or_none.return_value = org
    usage_result = MagicMock()
    usage_result.scalar_one_or_none.return_value = None
    db.execute.side_effect = [org_result, usage_result]

    resp = await activate_organization(
        id=org.id,
        request=mock_request,
        db=db,
        admin=mock_admin,
    )

    assert org.status == OrganizationStatus.ACTIVE
    assert resp.status == OrganizationStatus.ACTIVE
    assert db.add.call_args[0][0].details["restored_status"] == OrganizationStatus.ACTIVE.value


async def test_get_organization_not_found():
    db = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    db.execute.return_value = mock_result

    with pytest.raises(NotFoundError) as exc_info:
        await get_organization(id="org_not_here", db=db)
    assert exc_info.value.code == "ORGANIZATION_NOT_FOUND"


async def test_get_organization_with_subscription_and_usage():
    org = _create_mock_org(status=OrganizationStatus.ACTIVE)
    plan = MagicMock(spec=Plan)
    plan.name = "Business"

    sub = MagicMock(spec=Subscription)
    sub.id = "sub_999"
    sub.plan_id = "plan_biz"
    sub.plan = plan
    sub.status = SubscriptionStatus.ACTIVE
    sub.billing_cycle = BillingCycle.YEARLY
    sub.current_period_start = datetime.now(timezone.utc)
    sub.current_period_end = datetime.now(timezone.utc)
    sub.payment_gateway = PaymentGateway.RAZORPAY
    sub.admin_notes = "VIP Account"
    org.subscription = sub

    usage = MagicMock(spec=UsageRecord)
    usage.period_month = "2026-09"
    usage.total_calls = 150
    usage.total_minutes = 450.5
    usage.groq_llm_tokens = 50000
    usage.groq_stt_seconds = 27000.0
    usage.groq_tts_chars = 35000
    usage.groq_cost_usd = Decimal("12.3456")

    db = AsyncMock()
    org_result = MagicMock()
    org_result.scalar_one_or_none.return_value = org
    usage_result = MagicMock()
    usage_result.scalar_one_or_none.return_value = usage
    db.execute.side_effect = [org_result, usage_result]

    resp = await get_organization(id=org.id, db=db)

    assert resp.id == org.id
    assert resp.subscription is not None
    assert resp.subscription.plan_name == "Business"
    assert resp.subscription.billing_cycle == BillingCycle.YEARLY
    assert resp.usage_summary is not None
    assert resp.usage_summary.total_calls == 150
    assert resp.usage_summary.groq_cost_usd == Decimal("12.3456")


async def test_list_organizations_limit_offset_pagination():
    db = AsyncMock()
    org1 = _create_mock_org(org_id="org_1", status=OrganizationStatus.ACTIVE)
    org2 = _create_mock_org(org_id="org_2", status=OrganizationStatus.TRIAL)

    count_result = MagicMock()
    count_result.scalar.return_value = 2

    items_result = MagicMock()
    items_result.scalars.return_value.all.return_value = [org1, org2]

    db.execute.side_effect = [count_result, items_result]

    resp = await list_organizations(
        db=db,
        status=None,
        plan=None,
        search="test",
        limit=20,
        offset=0,
    )

    assert resp.total == 2
    assert len(resp.items) == 2
    assert resp.items[0].id == "org_1"
    assert resp.items[1].id == "org_2"
    assert resp.limit == 20
    assert resp.offset == 0
