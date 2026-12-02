"""Tests for Super Admin Audit Logs endpoints and router wiring (Module 3)."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.platform.audit import list_audit_logs
from app.core.ids import new_id
from app.main import app
from app.models.platform_audit_log import PlatformAuditLog
from app.models.platform_user import PlatformUser
from app.schemas.platform import PlatformAuditLogItem, PlatformPage


# ── 1. Route Registration Verification ──────────────────────────────────────


def test_platform_audit_routes_registered():
    routes: dict[str, set[str]] = {}
    for route in app.routes:
        if hasattr(route, "path") and hasattr(route, "methods"):
            routes.setdefault(route.path, set()).update(route.methods)

    assert "/api/platform/audit-logs" in routes
    assert "GET" in routes["/api/platform/audit-logs"]


def test_all_platform_routers_wired():
    """Verify all platform routers are wired into the main application."""
    routes: dict[str, set[str]] = {}
    for route in app.routes:
        if hasattr(route, "path") and hasattr(route, "methods"):
            routes.setdefault(route.path, set()).update(route.methods)

    # Auth
    assert "/api/platform/auth/login" in routes
    assert "/api/platform/auth/me" in routes
    # System
    assert "/api/platform/system/ai" in routes
    # Organizations
    assert "/api/platform/organizations" in routes
    assert "/api/platform/organizations/{id}" in routes
    # Plans
    assert "/api/platform/plans" in routes
    assert "/api/platform/plans/{id}" in routes
    # Subscriptions
    assert "/api/platform/subscriptions/{id}" in routes
    assert "/api/platform/subscriptions/{id}/admin-override" in routes
    # Audit Logs
    assert "/api/platform/audit-logs" in routes


# ── 2. Endpoint Unit Tests ───────────────────────────────────────────────────


def _create_mock_log(
    log_id: str = "log_1",
    user_id: str = "pu_1",
    user_email: str = "superadmin@vocai.ai",
    action: str = "organization.suspend",
    target_org_id: str | None = "org_1",
    details: dict | None = None,
    created_at: datetime | None = None,
) -> PlatformAuditLog:
    user = MagicMock(spec=PlatformUser)
    user.id = user_id
    user.email = user_email
    user.full_name = "Super Admin"

    log = MagicMock(spec=PlatformAuditLog)
    log.id = log_id
    log.platform_user_id = user_id
    log.platform_user = user
    log.action = action
    log.target_org_id = target_org_id
    log.details = details or {"reason": "Non-payment"}
    log.ip_address = "127.0.0.1"
    log.created_at = created_at or datetime.now(timezone.utc)
    return log


async def test_list_audit_logs_unfiltered():
    log1 = _create_mock_log(log_id="l1", action="organization.suspend")
    log2 = _create_mock_log(log_id="l2", action="plan.create")

    db = AsyncMock()
    count_result = MagicMock()
    count_result.scalar.return_value = 2

    items_result = MagicMock()
    items_result.scalars.return_value.all.return_value = [log1, log2]

    db.execute.side_effect = [count_result, items_result]

    resp = await list_audit_logs(
        db=db,
        organization_id=None,
        actor=None,
        action=None,
        start_date=None,
        end_date=None,
        limit=50,
        offset=0,
    )

    assert isinstance(resp, PlatformPage)
    assert resp.total == 2
    assert len(resp.items) == 2
    assert resp.items[0].id == "l1"
    assert resp.items[0].actor_email == "superadmin@vocai.ai"
    assert resp.items[0].action == "organization.suspend"
    assert resp.items[1].id == "l2"
    assert resp.items[1].action == "plan.create"


async def test_list_audit_logs_filtered_by_org_and_action():
    log = _create_mock_log(log_id="l1", action="organization.suspend", target_org_id="org_target")

    db = AsyncMock()
    count_result = MagicMock()
    count_result.scalar.return_value = 1

    items_result = MagicMock()
    items_result.scalars.return_value.all.return_value = [log]

    db.execute.side_effect = [count_result, items_result]

    resp = await list_audit_logs(
        db=db,
        organization_id="org_target",
        actor=None,
        action="organization.suspend",
        start_date=None,
        end_date=None,
        limit=10,
        offset=0,
    )

    assert resp.total == 1
    assert len(resp.items) == 1
    assert resp.items[0].target_org_id == "org_target"
    assert resp.items[0].action == "organization.suspend"


async def test_list_audit_logs_filtered_by_actor_and_date_range():
    start = datetime(2026, 9, 1, 0, 0, 0)
    end = datetime(2026, 9, 30, 23, 59, 59)
    log = _create_mock_log(log_id="l_date", user_email="ops@vocai.ai", created_at=datetime(2026, 9, 15, 12, 0, 0))

    db = AsyncMock()
    count_result = MagicMock()
    count_result.scalar.return_value = 1

    items_result = MagicMock()
    items_result.scalars.return_value.all.return_value = [log]

    db.execute.side_effect = [count_result, items_result]

    resp = await list_audit_logs(
        db=db,
        organization_id=None,
        actor="ops@vocai.ai",
        action=None,
        start_date=start,
        end_date=end,
        limit=20,
        offset=0,
    )

    assert resp.total == 1
    assert resp.items[0].actor_email == "ops@vocai.ai"
