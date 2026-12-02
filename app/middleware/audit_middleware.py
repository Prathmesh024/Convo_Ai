"""
Section 11 / Rule 9: write ``org_audit_logs`` for every successful
POST/PUT/PATCH/DELETE under ``/api/v1``.

The row is written AFTER the response has been sent (no added latency) in its
own session. Endpoints can refine the defaults through ``request.state``:

* ``audit_action``   — e.g. ``"campaign.start"``
* ``audit_resource`` — ``(resource_type, resource_id)``
* ``audit_changes``  — before/after diff
* ``audit_skip``     — True when the service already wrote a precise row

Default naming from the path: ``POST /agents`` → ``agent.create``,
``PUT /agents/{id}`` → ``agent.update``, ``POST /campaigns/{id}/start`` →
``campaign.start``, ``DELETE /agents/{id}/tools/{tid}`` → ``agent.tools.delete``.
"""

import logging
from typing import Any, Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.ids import is_valid_id
from app.database import AsyncSessionLocal
from app.services.audit_service import add_org_audit

logger = logging.getLogger(__name__)

WRITE_METHODS: Final[frozenset[str]] = frozenset({"POST", "PUT", "PATCH", "DELETE"})
VERBS: Final[dict[str, str]] = {"POST": "create", "PUT": "update", "PATCH": "update", "DELETE": "delete"}


def _singular(word: str) -> str:
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def describe(method: str, path_after_prefix: str) -> tuple[str, str, str | None]:
    """(action, resource_type, resource_id) for a write request path."""
    parts = [part for part in path_after_prefix.strip("/").split("/") if part]
    if not parts:
        return f"api.{VERBS[method]}", "api", None
    resource_type = _singular(parts[0])
    resource_id = next((part for part in parts[1:] if is_valid_id(part)), None)
    named = [part for part in parts[1:] if not is_valid_id(part)]
    if not named or is_valid_id(parts[-1]):
        action = ".".join([resource_type, *named, VERBS[method]])
    else:
        action = ".".join([resource_type, *named])
    return action[:200], resource_type[:100], resource_id


class AuditLogMiddleware:
    def __init__(self, app: ASGIApp, *, path_prefix: str) -> None:
        self.app = app
        self.prefix = path_prefix.rstrip("/")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        method = scope.get("method", "")
        path: str = scope.get("path", "")
        if scope["type"] != "http" or method not in WRITE_METHODS or not path.startswith(self.prefix + "/"):
            await self.app(scope, receive, send)
            return

        state: dict[str, Any] = scope.setdefault("state", {})
        response_status = {"code": 500}

        async def capture_status(message: Message) -> None:
            if message["type"] == "http.response.start":
                response_status["code"] = message["status"]
            await send(message)

        await self.app(scope, receive, capture_status)

        organization_id = state.get("organization_id")
        if response_status["code"] >= 400 or not organization_id or state.get("audit_skip"):
            return
        action, resource_type, resource_id = describe(method, path[len(self.prefix) :])
        action = state.get("audit_action") or action
        if state.get("audit_resource"):
            resource_type, resource_id = state["audit_resource"]
        client = scope.get("client")
        try:
            async with AsyncSessionLocal() as session:
                add_org_audit(
                    session,
                    organization_id=organization_id,
                    user_id=state.get("user_id"),
                    action=action,
                    resource_type=resource_type,
                    resource_id=resource_id if resource_id and len(resource_id) <= 26 else None,
                    changes=state.get("audit_changes"),
                    ip_address=client[0][:45] if client else None,
                )
                await session.commit()
        except Exception:  # noqa: BLE001 - auditing must never break a completed request
            logger.exception("Failed to write org audit log", extra={"action": action})
