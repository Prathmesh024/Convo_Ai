"""Tests for Organization Phone Numbers management endpoints (Module 5)."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.api.v1.phone_numbers import (
    create_phone_number,
    delete_phone_number,
    list_phone_numbers,
    update_phone_number,
)
from app.core.exceptions import ConflictError, NotFoundError
from app.main import app
from app.models.agent import Agent
from app.models.enums import (
    CampaignStatus,
    PhoneNumberDirection,
    SystemRole,
    TelephonyProviderName,
    UserStatus,
)
from app.models.phone_number import PhoneNumber
from app.models.role import Role
from app.models.user import User
from app.schemas.phone_number import (
    PhoneNumberCreateRequest,
    PhoneNumberResponse,
    PhoneNumberUpdateRequest,
)


# ── Fixtures & Helpers ───────────────────────────────────────────────────────


def _create_mock_user(
    user_id: str = "u_admin",
    org_id: str = "org_test",
    role_name: str = "ADMIN",
) -> User:
    role = MagicMock(spec=Role)
    role.name = role_name

    user = MagicMock(spec=User)
    user.id = user_id
    user.organization_id = org_id
    user.email = "admin@acme.com"
    user.role = role
    user.status = UserStatus.ACTIVE
    return user


def _create_mock_phone_number(
    pn_id: str = "pn_1",
    org_id: str = "org_test",
    number: str = "+919876543210",
    provider: TelephonyProviderName = TelephonyProviderName.TWILIO,
    agent_id: str | None = None,
    direction: PhoneNumberDirection = PhoneNumberDirection.BOTH,
    is_active: bool = True,
) -> PhoneNumber:
    pn = MagicMock(spec=PhoneNumber)
    pn.id = pn_id
    pn.organization_id = org_id
    pn.number = number
    pn.provider = provider
    pn.provider_sid = "sid_123"
    pn.agent_id = agent_id
    pn.direction = direction
    pn.is_active = is_active
    pn.created_at = datetime.now(timezone.utc)
    return pn


@pytest.fixture
def mock_request() -> Request:
    req = MagicMock(spec=Request)
    req.state = MagicMock()
    return req


# ── 1. Schema Validation Tests ───────────────────────────────────────────────


def test_phone_number_create_schema_valid():
    req = PhoneNumberCreateRequest(
        number="+919876543210",
        provider=TelephonyProviderName.TWILIO,
        direction=PhoneNumberDirection.BOTH,
    )
    assert req.number == "+919876543210"
    assert req.provider == TelephonyProviderName.TWILIO
    assert req.direction == PhoneNumberDirection.BOTH


def test_phone_number_create_schema_invalid_e164():
    # Missing leading +
    with pytest.raises(ValidationError):
        PhoneNumberCreateRequest(
            number="919876543210",
            provider=TelephonyProviderName.EXOTEL,
        )

    # Invalid characters
    with pytest.raises(ValidationError):
        PhoneNumberCreateRequest(
            number="+91-98765-43210",
            provider=TelephonyProviderName.PLIVO,
        )


def test_phone_number_create_schema_invalid_provider():
    with pytest.raises(ValidationError):
        PhoneNumberCreateRequest(
            number="+919876543210",
            provider="unsupported_provider",  # type: ignore[arg-type]
        )


# ── 2. Route Registration Verification ──────────────────────────────────────


def test_v1_phone_numbers_routes_registered():
    routes: dict[str, set[str]] = {}
    for route in app.routes:
        if hasattr(route, "path") and hasattr(route, "methods"):
            routes.setdefault(route.path, set()).update(route.methods)

    assert "/api/v1/phone-numbers" in routes
    assert "GET" in routes["/api/v1/phone-numbers"]
    assert "POST" in routes["/api/v1/phone-numbers"]

    assert "/api/v1/phone-numbers/{id}" in routes
    assert "PATCH" in routes["/api/v1/phone-numbers/{id}"]
    assert "DELETE" in routes["/api/v1/phone-numbers/{id}"]


# ── 3. Endpoint Logic Tests ──────────────────────────────────────────────────


async def test_list_phone_numbers():
    user = _create_mock_user()
    pn1 = _create_mock_phone_number(pn_id="pn_1", number="+919876543210")
    pn2 = _create_mock_phone_number(pn_id="pn_2", number="+919876543211")

    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [pn1, pn2]
    db.execute.return_value = result

    resp = await list_phone_numbers(current_user=user, db=db)
    assert len(resp) == 2
    assert resp[0].number == "+919876543210"
    assert resp[1].number == "+919876543211"


async def test_create_phone_number_duplicate_conflict(mock_request):
    admin = _create_mock_user()
    db = AsyncMock()
    existing = _create_mock_phone_number(number="+919876543210")
    result = MagicMock()
    result.scalar_one_or_none.return_value = existing
    db.execute.return_value = result

    payload = PhoneNumberCreateRequest(
        number="+919876543210",
        provider=TelephonyProviderName.TWILIO,
    )
    with pytest.raises(ConflictError) as exc_info:
        await create_phone_number(payload=payload, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "PHONE_NUMBER_ALREADY_EXISTS"


async def test_create_phone_number_agent_not_found(mock_request):
    admin = _create_mock_user()
    db = AsyncMock()
    # 1. Number check: available
    num_check = MagicMock()
    num_check.scalar_one_or_none.return_value = None
    # 2. Agent check: not found in org
    agent_check = MagicMock()
    agent_check.scalar_one_or_none.return_value = None
    db.execute.side_effect = [num_check, agent_check]

    payload = PhoneNumberCreateRequest(
        number="+919876543210",
        provider=TelephonyProviderName.TWILIO,
        agent_id="ag_unknown",
    )
    with pytest.raises(NotFoundError) as exc_info:
        await create_phone_number(payload=payload, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "AGENT_NOT_FOUND"


async def test_create_phone_number_success(mock_request):
    admin = _create_mock_user()
    agent = MagicMock(spec=Agent)
    agent.id = "ag_1"

    db = AsyncMock()
    db.add = MagicMock()
    num_check = MagicMock()
    num_check.scalar_one_or_none.return_value = None
    agent_check = MagicMock()
    agent_check.scalar_one_or_none.return_value = agent
    db.execute.side_effect = [num_check, agent_check]

    payload = PhoneNumberCreateRequest(
        number="+919876543210",
        provider=TelephonyProviderName.EXOTEL,
        provider_sid="exotel_sid_123",
        direction=PhoneNumberDirection.INBOUND,
        agent_id="ag_1",
    )
    resp = await create_phone_number(payload=payload, current_user=admin, request=mock_request, db=db)

    assert resp.number == "+919876543210"
    assert resp.provider == TelephonyProviderName.EXOTEL
    assert resp.direction == PhoneNumberDirection.INBOUND
    assert resp.agent_id == "ag_1"

    db.commit.assert_awaited_once()
    assert mock_request.state.audit_action == "phone_number.create"
    assert mock_request.state.audit_changes["provider"] == "exotel"


async def test_update_phone_number_not_found(mock_request):
    admin = _create_mock_user()
    db = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = None
    db.execute.return_value = res

    payload = PhoneNumberUpdateRequest(is_active=False)
    with pytest.raises(NotFoundError) as exc_info:
        await update_phone_number(id="pn_none", payload=payload, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "PHONE_NUMBER_NOT_FOUND"


async def test_update_phone_number_agent_not_found(mock_request):
    admin = _create_mock_user()
    pn = _create_mock_phone_number()

    db = AsyncMock()
    pn_check = MagicMock()
    pn_check.scalar_one_or_none.return_value = pn
    agent_check = MagicMock()
    agent_check.scalar_one_or_none.return_value = None
    db.execute.side_effect = [pn_check, agent_check]

    payload = PhoneNumberUpdateRequest(agent_id="ag_missing")
    with pytest.raises(NotFoundError) as exc_info:
        await update_phone_number(id=pn.id, payload=payload, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "AGENT_NOT_FOUND"


async def test_update_phone_number_success(mock_request):
    admin = _create_mock_user()
    pn = _create_mock_phone_number(direction=PhoneNumberDirection.BOTH, is_active=True)

    db = AsyncMock()
    pn_check = MagicMock()
    pn_check.scalar_one_or_none.return_value = pn
    db.execute.return_value = pn_check

    payload = PhoneNumberUpdateRequest(direction=PhoneNumberDirection.OUTBOUND, is_active=False)
    resp = await update_phone_number(id=pn.id, payload=payload, current_user=admin, request=mock_request, db=db)

    assert pn.direction == PhoneNumberDirection.OUTBOUND
    assert pn.is_active is False
    db.commit.assert_awaited_once()
    assert mock_request.state.audit_action == "phone_number.update"
    assert mock_request.state.audit_changes["direction"]["new"] == "OUTBOUND"


async def test_delete_phone_number_blocked_by_active_campaign(mock_request):
    admin = _create_mock_user()
    pn = _create_mock_phone_number()

    db = AsyncMock()
    pn_check = MagicMock()
    pn_check.scalar_one_or_none.return_value = pn
    campaign_count = MagicMock()
    campaign_count.scalar.return_value = 2  # 2 active campaigns reference this number
    db.execute.side_effect = [pn_check, campaign_count]

    with pytest.raises(ConflictError) as exc_info:
        await delete_phone_number(id=pn.id, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "PHONE_NUMBER_IN_USE_BY_CAMPAIGN"


async def test_delete_phone_number_success(mock_request):
    admin = _create_mock_user()
    pn = _create_mock_phone_number(number="+919876543210")

    db = AsyncMock()
    db.delete = AsyncMock()
    pn_check = MagicMock()
    pn_check.scalar_one_or_none.return_value = pn
    campaign_count = MagicMock()
    campaign_count.scalar.return_value = 0  # No active campaigns
    db.execute.side_effect = [pn_check, campaign_count]

    resp = await delete_phone_number(id=pn.id, current_user=admin, request=mock_request, db=db)
    assert "deleted successfully" in resp.message
    db.delete.assert_awaited_once_with(pn)
    db.commit.assert_awaited_once()
    assert mock_request.state.audit_action == "phone_number.delete"
    assert mock_request.state.audit_changes["number"] == "+919876543210"
