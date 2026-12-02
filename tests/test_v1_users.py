"""Tests for Organization User / Team management endpoints (Module 4)."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError
from starlette.requests import Request

from app.api.v1.users import delete_user, invite_user, list_users, update_user
from app.core.exceptions import ConflictError, NotFoundError
from app.core.ids import new_id
from app.main import app
from app.models.enums import SystemRole, UserStatus
from app.models.organization import Organization
from app.models.role import Role
from app.models.user import User
from app.schemas.user import UserInviteRequest, UserResponse, UserUpdateRequest


# ── Fixtures & Helpers ───────────────────────────────────────────────────────


def _create_mock_role(name: str = "ADMIN", is_system: bool = True) -> Role:
    role = MagicMock(spec=Role)
    role.id = f"role_{name.lower()}"
    role.name = name
    role.is_system = is_system
    role.organization_id = None
    return role


def _create_mock_org(org_id: str = "org_test") -> Organization:
    org = MagicMock(spec=Organization)
    org.id = org_id
    org.name = "Acme Technologies"
    return org


def _create_mock_user(
    user_id: str = "u1",
    org_id: str = "org_test",
    email: str = "admin@acme.com",
    role_name: str = "ADMIN",
    status: UserStatus = UserStatus.ACTIVE,
) -> User:
    user = MagicMock(spec=User)
    user.id = user_id
    user.organization_id = org_id
    user.email = email
    user.full_name = "Admin User"
    user.role_id = f"role_{role_name.lower()}"
    user.role = _create_mock_role(role_name)
    user.status = status
    user.last_login_at = None
    user.created_at = datetime.now(timezone.utc)
    user.updated_at = datetime.now(timezone.utc)
    user.organization = _create_mock_org(org_id)
    return user


@pytest.fixture
def mock_request() -> Request:
    req = MagicMock(spec=Request)
    req.state = MagicMock()
    return req


# ── 1. Schema Tests ──────────────────────────────────────────────────────────


def test_invite_request_schema_valid():
    req = UserInviteRequest(
        email="developer@acme.com",
        full_name="Jane Doe",
        role=SystemRole.MANAGER,
    )
    assert req.email == "developer@acme.com"
    assert req.full_name == "Jane Doe"
    assert req.role == SystemRole.MANAGER


def test_invite_request_schema_invalid_email():
    with pytest.raises(ValidationError):
        UserInviteRequest(
            email="not-an-email",
            full_name="Jane Doe",
        )


def test_invite_request_schema_forbids_extra():
    with pytest.raises(ValidationError):
        UserInviteRequest(
            email="dev@acme.com",
            full_name="Jane Doe",
            extra_field="rejected",
        )


def test_user_update_request_optional_fields():
    req = UserUpdateRequest(full_name="Updated Name")
    assert req.full_name == "Updated Name"
    assert req.role is None
    assert req.status is None
    assert req.is_active is None


# ── 2. Route Registration Verification ──────────────────────────────────────


def test_v1_users_routes_registered():
    routes: dict[str, set[str]] = {}
    for route in app.routes:
        if hasattr(route, "path") and hasattr(route, "methods"):
            routes.setdefault(route.path, set()).update(route.methods)

    assert "/api/v1/users" in routes
    assert "GET" in routes["/api/v1/users"]

    assert "/api/v1/users/invite" in routes
    assert "POST" in routes["/api/v1/users/invite"]

    assert "/api/v1/users/{id}" in routes
    assert "PATCH" in routes["/api/v1/users/{id}"]
    assert "DELETE" in routes["/api/v1/users/{id}"]


# ── 3. Endpoint Logic Tests ──────────────────────────────────────────────────


async def test_list_users():
    admin = _create_mock_user(user_id="u1", role_name="ADMIN")
    member = _create_mock_user(user_id="u2", email="member@acme.com", role_name="VIEWER")

    db = AsyncMock()
    result = MagicMock()
    result.scalars.return_value.all.return_value = [admin, member]
    db.execute.return_value = result

    resp = await list_users(current_user=admin, db=db)
    assert len(resp) == 2
    assert resp[0].email == "admin@acme.com"
    assert resp[0].role_name == "ADMIN"
    assert resp[1].email == "member@acme.com"
    assert resp[1].role_name == "VIEWER"


async def test_invite_user_duplicate_email_conflict(mock_request):
    admin = _create_mock_user()
    db = AsyncMock()
    existing_user = _create_mock_user(email="taken@acme.com")
    result = MagicMock()
    result.scalar_one_or_none.return_value = existing_user
    db.execute.return_value = result

    payload = UserInviteRequest(email="taken@acme.com", full_name="New Member")
    with pytest.raises(ConflictError) as exc_info:
        await invite_user(payload=payload, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "EMAIL_ALREADY_EXISTS"


async def test_invite_user_role_not_found(mock_request):
    admin = _create_mock_user()
    db = AsyncMock()
    # 1. Email check returns None (email available)
    email_check = MagicMock()
    email_check.scalar_one_or_none.return_value = None
    # 2. Role lookup returns None
    role_check = MagicMock()
    role_check.scalar_one_or_none.return_value = None
    db.execute.side_effect = [email_check, role_check]

    payload = UserInviteRequest(email="new@acme.com", full_name="New Member", role=SystemRole.MANAGER)
    with pytest.raises(NotFoundError) as exc_info:
        await invite_user(payload=payload, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "ROLE_NOT_FOUND"


@patch("app.api.v1.users.email_service.send", new_callable=AsyncMock)
async def test_invite_user_success(mock_email_send, mock_request):
    admin = _create_mock_user()
    role = _create_mock_role("VIEWER")

    db = AsyncMock()
    db.add = MagicMock()
    # 1. Email check: None
    email_check = MagicMock()
    email_check.scalar_one_or_none.return_value = None
    # 2. Role check: found
    role_check = MagicMock()
    role_check.scalar_one_or_none.return_value = role
    db.execute.side_effect = [email_check, role_check]

    payload = UserInviteRequest(email="invitee@acme.com", full_name="Invited Dev", role=SystemRole.VIEWER)
    resp = await invite_user(payload=payload, current_user=admin, request=mock_request, db=db)

    assert resp.email == "invitee@acme.com"
    assert resp.status == UserStatus.INVITED
    assert resp.role_name == "VIEWER"

    db.commit.assert_awaited_once()
    mock_email_send.assert_awaited_once()
    assert mock_request.state.audit_action == "user.invite"
    assert mock_request.state.audit_changes["status"] == "INVITED"


async def test_update_user_not_found(mock_request):
    admin = _create_mock_user()
    db = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = None
    db.execute.return_value = res

    payload = UserUpdateRequest(full_name="New Name")
    with pytest.raises(NotFoundError) as exc_info:
        await update_user(id="u_none", payload=payload, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "USER_NOT_FOUND"


async def test_update_user_self_demotion_forbidden(mock_request):
    admin = _create_mock_user(user_id="admin_1", role_name="ADMIN")
    db = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = admin
    db.execute.return_value = res

    payload = UserUpdateRequest(role=SystemRole.VIEWER)
    with pytest.raises(ConflictError) as exc_info:
        await update_user(id="admin_1", payload=payload, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "SELF_DEMOTION_FORBIDDEN"


async def test_update_user_self_deactivation_forbidden(mock_request):
    admin = _create_mock_user(user_id="admin_1", role_name="ADMIN")
    db = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = admin
    db.execute.return_value = res

    payload = UserUpdateRequest(is_active=False)
    with pytest.raises(ConflictError) as exc_info:
        await update_user(id="admin_1", payload=payload, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "SELF_DEACTIVATION_FORBIDDEN"


async def test_update_user_last_admin_demotion_forbidden(mock_request):
    admin = _create_mock_user(user_id="admin_1", role_name="ADMIN")
    other_admin = _create_mock_user(user_id="admin_2", role_name="ADMIN")

    db = AsyncMock()
    # 1. Target user lookup
    user_res = MagicMock()
    user_res.scalar_one_or_none.return_value = other_admin
    # 2. Active admin count: only 1 remaining
    count_res = MagicMock()
    count_res.scalar.return_value = 1
    db.execute.side_effect = [user_res, count_res]

    payload = UserUpdateRequest(role=SystemRole.MANAGER)
    with pytest.raises(ConflictError) as exc_info:
        await update_user(id="admin_2", payload=payload, current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "LAST_ADMIN_PROTECTED"


async def test_update_user_success(mock_request):
    admin = _create_mock_user(user_id="admin_1", role_name="ADMIN")
    target = _create_mock_user(user_id="user_2", role_name="VIEWER", status=UserStatus.ACTIVE)
    new_role = _create_mock_role("MANAGER")

    db = AsyncMock()
    # 1. User lookup
    user_res = MagicMock()
    user_res.scalar_one_or_none.return_value = target
    # 2. Role lookup
    role_res = MagicMock()
    role_res.scalar_one_or_none.return_value = new_role
    db.execute.side_effect = [user_res, role_res]

    payload = UserUpdateRequest(full_name="Promoted Manager", role=SystemRole.MANAGER)
    resp = await update_user(id="user_2", payload=payload, current_user=admin, request=mock_request, db=db)

    assert target.full_name == "Promoted Manager"
    assert target.role_id == new_role.id
    db.commit.assert_awaited_once()
    assert mock_request.state.audit_action == "user.update"
    assert mock_request.state.audit_changes["role"]["new"] == "MANAGER"


async def test_delete_user_self_deletion_forbidden(mock_request):
    admin = _create_mock_user(user_id="admin_1")
    db = AsyncMock()
    res = MagicMock()
    res.scalar_one_or_none.return_value = admin
    db.execute.return_value = res

    with pytest.raises(ConflictError) as exc_info:
        await delete_user(id="admin_1", current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "SELF_DELETION_FORBIDDEN"


async def test_delete_user_last_admin_forbidden(mock_request):
    admin = _create_mock_user(user_id="admin_1")
    other_admin = _create_mock_user(user_id="admin_2", role_name="ADMIN")

    db = AsyncMock()
    user_res = MagicMock()
    user_res.scalar_one_or_none.return_value = other_admin
    count_res = MagicMock()
    count_res.scalar.return_value = 1  # Only 1 admin in org
    db.execute.side_effect = [user_res, count_res]

    with pytest.raises(ConflictError) as exc_info:
        await delete_user(id="admin_2", current_user=admin, request=mock_request, db=db)
    assert exc_info.value.code == "LAST_ADMIN_PROTECTED"


async def test_delete_user_success(mock_request):
    admin = _create_mock_user(user_id="admin_1")
    target = _create_mock_user(user_id="user_2", role_name="VIEWER", status=UserStatus.ACTIVE)

    db = AsyncMock()
    user_res = MagicMock()
    user_res.scalar_one_or_none.return_value = target
    db.execute.return_value = user_res

    resp = await delete_user(id="user_2", current_user=admin, request=mock_request, db=db)
    assert "deactivated" in resp.message
    assert target.status == UserStatus.DISABLED
    db.commit.assert_awaited_once()
    assert mock_request.state.audit_action == "user.delete"
    assert mock_request.state.audit_changes["status"]["new"] == "DISABLED"
