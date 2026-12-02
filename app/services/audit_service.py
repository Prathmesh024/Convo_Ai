"""Helpers for writing audit records explicitly from services."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.ids import new_id
from app.models import OrgAuditLog, PlatformAuditLog


def add_org_audit(
    db: AsyncSession,
    *,
    organization_id: str,
    action: str,
    resource_type: str,
    user_id: str | None = None,
    resource_id: str | None = None,
    changes: dict[str, Any] | None = None,
    ip_address: str | None = None,
) -> OrgAuditLog:
    """Stage an org audit row in the caller's transaction (committed with the change it records)."""
    entry = OrgAuditLog(
        id=new_id(),
        organization_id=organization_id,
        user_id=user_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        changes=changes,
        ip_address=ip_address,
    )
    db.add(entry)
    return entry


def add_platform_audit(
    db: AsyncSession,
    *,
    platform_user_id: str,
    action: str,
    target_org_id: str | None = None,
    details: dict[str, Any] | None = None,
    ip_address: str | None = None,
) -> PlatformAuditLog:
    entry = PlatformAuditLog(
        id=new_id(),
        platform_user_id=platform_user_id,
        action=action,
        target_org_id=target_org_id,
        details=details,
        ip_address=ip_address,
    )
    db.add(entry)
    return entry
