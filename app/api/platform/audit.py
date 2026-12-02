"""Super Admin audit log inspection endpoints (/api/platform/audit-logs)."""

from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import selectinload

from app.api.deps import DbSession, require_super_admin
from app.models import PlatformAuditLog, PlatformUser
from app.schemas.platform import PlatformAuditLogItem, PlatformPage

router = APIRouter(
    prefix="/audit-logs",
    tags=["Audit Logs (Super Admin)"],
    dependencies=[Depends(require_super_admin)],
)


@router.get("", response_model=PlatformPage[PlatformAuditLogItem], summary="Query platform audit logs")
async def list_audit_logs(
    db: DbSession,
    organization_id: str | None = Query(default=None, description="Filter by target organization ID"),
    actor: str | None = Query(default=None, description="Filter by admin ID, email or name"),
    action: str | None = Query(default=None, description="Filter by action name (e.g. organization.suspend)"),
    start_date: datetime | None = Query(default=None, description="Filter logs on or after this timestamp"),
    end_date: datetime | None = Query(default=None, description="Filter logs on or before this timestamp"),
    limit: int = Query(default=50, ge=1, le=100, description="Items to return"),
    offset: int = Query(default=0, ge=0, description="Items to skip"),
) -> PlatformPage[PlatformAuditLogItem]:
    """Retrieve platform audit logs with pagination and filters."""
    filters = []

    if organization_id is not None and organization_id.strip():
        filters.append(PlatformAuditLog.target_org_id == organization_id.strip())

    if action is not None and action.strip():
        filters.append(PlatformAuditLog.action.ilike(f"%{action.strip()}%"))

    if actor is not None and actor.strip():
        a_term = actor.strip()
        filters.append(
            or_(
                PlatformAuditLog.platform_user_id == a_term,
                PlatformAuditLog.platform_user.has(
                    or_(
                        PlatformUser.email.ilike(f"%{a_term}%"),
                        PlatformUser.full_name.ilike(f"%{a_term}%"),
                    )
                ),
            )
        )

    if start_date is not None:
        filters.append(PlatformAuditLog.created_at >= start_date)

    if end_date is not None:
        filters.append(PlatformAuditLog.created_at <= end_date)

    # Total count query
    count_stmt = select(func.count(PlatformAuditLog.id))
    if filters:
        count_stmt = count_stmt.where(and_(*filters))
    total = (await db.execute(count_stmt)).scalar() or 0

    # Paginated rows query
    stmt = (
        select(PlatformAuditLog)
        .options(selectinload(PlatformAuditLog.platform_user))
        .order_by(PlatformAuditLog.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    if filters:
        stmt = stmt.where(and_(*filters))

    rows = (await db.execute(stmt)).scalars().all()

    items = [
        PlatformAuditLogItem(
            id=log.id,
            platform_user_id=log.platform_user_id,
            actor_email=log.platform_user.email if log.platform_user else None,
            actor_name=log.platform_user.full_name if log.platform_user else None,
            action=log.action,
            target_org_id=log.target_org_id,
            details=log.details,
            ip_address=log.ip_address,
            created_at=log.created_at,
        )
        for log in rows
    ]

    return PlatformPage[PlatformAuditLogItem](
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )
