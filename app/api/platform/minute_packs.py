"""
Super Admin Add-On Minute Pack Catalogue Endpoints (/api/platform/minute-packs).

What this file does / Why it lives here:
This module provides Super Admin CRUD capabilities for managing the global add-on
minute package catalogue. Changes here define the packs available for tenant purchase,
track before/after diffs in platform_audit_logs, enforce soft-delete immutability for past
transactions, and ensure strict platform authorization.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import func, select

from app.api.deps import DbSession, client_ip, require_super_admin
from app.core.exceptions import ConflictError, NotFoundError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models.minute_pack import MinutePack
from app.models.platform_user import PlatformUser
from app.schemas.minute_pack import (
    MinutePackCreate,
    MinutePackResponse,
    MinutePackUpdate,
)
from app.services.audit_service import add_platform_audit

router = APIRouter(
    prefix="/minute-packs",
    tags=["Minute Packs (Super Admin)"],
    dependencies=[Depends(require_super_admin)],
)

SuperAdmin = Annotated[PlatformUser, Depends(require_super_admin)]


@router.post(
    "",
    response_model=MinutePackResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new add-on minute pack",
)
async def create_minute_pack(
    payload: MinutePackCreate,
    request: Request,
    db: DbSession,
    admin: SuperAdmin,
) -> MinutePackResponse:
    """
    Create a new add-on minute pack in the global catalogue.
    Enforces unique name across active packs and logs platform audit history.
    """
    # Enforce unique name (case-insensitive across non-deleted packs)
    existing = (
        await db.execute(
            select(MinutePack).where(
                func.lower(MinutePack.name) == func.lower(payload.name.strip()),
                MinutePack.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()

    if existing is not None:
        raise ConflictError(
            f"Minute pack with name '{payload.name}' already exists",
            code="MINUTE_PACK_NAME_EXISTS",
        )

    pack = MinutePack(
        id=new_id(),
        name=payload.name.strip(),
        description=payload.description.strip() if payload.description else None,
        minutes=payload.minutes,
        price_paise=payload.price_paise,
        currency=payload.currency,
        validity_days=payload.validity_days,
        is_active=payload.is_active,
        sort_order=payload.sort_order,
        created_by_platform_user_id=admin.id,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(pack)

    add_platform_audit(
        db,
        platform_user_id=admin.id,
        action="minute_pack.create",
        details={
            "minute_pack_id": pack.id,
            "name": pack.name,
            "minutes": pack.minutes,
            "price_paise": pack.price_paise,
            "currency": pack.currency,
            "validity_days": pack.validity_days,
            "is_active": pack.is_active,
            "sort_order": pack.sort_order,
        },
        ip_address=client_ip(request),
    )

    await db.commit()
    await db.refresh(pack)
    return MinutePackResponse.model_validate(pack)


@router.get(
    "",
    response_model=list[MinutePackResponse],
    summary="List all add-on minute packs (Super Admin)",
)
async def list_minute_packs(
    db: DbSession,
    is_active: Annotated[bool | None, Query(description="Filter by active status")] = None,
    include_deleted: Annotated[bool, Query(description="Include soft-deleted packs")] = False,
    page: Annotated[int, Query(ge=1, description="Page number (1-indexed)")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="Items per page")] = 50,
) -> list[MinutePackResponse]:
    """
    List all add-on minute packs with filtering and pagination.
    Super Admins can view inactive and soft-deleted packages.
    """
    stmt = select(MinutePack)

    if not include_deleted:
        stmt = stmt.where(MinutePack.deleted_at.is_(None))

    if is_active is not None:
        stmt = stmt.where(MinutePack.is_active == is_active)

    stmt = (
        stmt.order_by(MinutePack.sort_order.asc(), MinutePack.created_at.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )

    packs = (await db.execute(stmt)).scalars().all()
    return [MinutePackResponse.model_validate(p) for p in packs]


@router.get(
    "/{id}",
    response_model=MinutePackResponse,
    summary="Get minute pack details (Super Admin)",
)
async def get_minute_pack(
    id: str,
    db: DbSession,
) -> MinutePackResponse:
    """Retrieve full details of a single minute package by ID."""
    pack = (await db.execute(select(MinutePack).where(MinutePack.id == id))).scalar_one_or_none()
    if pack is None:
        raise NotFoundError(f"Minute pack '{id}' not found", code="MINUTE_PACK_NOT_FOUND")

    return MinutePackResponse.model_validate(pack)


@router.patch(
    "/{id}",
    response_model=MinutePackResponse,
    summary="Update minute pack attributes (Super Admin)",
)
async def update_minute_pack(
    id: str,
    payload: MinutePackUpdate,
    request: Request,
    db: DbSession,
    admin: SuperAdmin,
) -> MinutePackResponse:
    """
    Update an existing minute pack.

    # ─────────────────────────────────────────────────────────────────────────
    # ARCHITECTURAL GUARANTEE: PRICE SNAPSHOT IMMUTABILITY
    # ─────────────────────────────────────────────────────────────────────────
    # Changing a pack's price or minutes in this catalogue MUST NEVER mutate
    # past transactions or existing minute grants:
    # 1. Past `MinutePackTransaction` rows already preserve an immutable record
    #    of `amount_paise` charged at payment time.
    # 2. Past `MinuteGrant` rows store the exact `seconds_granted` (minutes * 60)
    #    credited to the organization at the time of purchase.
    # Modifying catalogue pricing or minute quotas only affects future orders.
    # ─────────────────────────────────────────────────────────────────────────
    """
    pack = (await db.execute(select(MinutePack).where(MinutePack.id == id))).scalar_one_or_none()
    if pack is None or pack.deleted_at is not None:
        raise NotFoundError(f"Minute pack '{id}' not found", code="MINUTE_PACK_NOT_FOUND")

    # Name uniqueness check if name is being changed
    if payload.name is not None and payload.name.strip().lower() != pack.name.lower():
        existing_name = (
            await db.execute(
                select(MinutePack).where(
                    func.lower(MinutePack.name) == func.lower(payload.name.strip()),
                    MinutePack.id != id,
                    MinutePack.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if existing_name is not None:
            raise ConflictError(
                f"Minute pack name '{payload.name}' is already taken",
                code="MINUTE_PACK_NAME_EXISTS",
            )

    # Track before/after diff for platform audit logs
    changes: dict[str, dict[str, Any]] = {}
    update_data = payload.model_dump(exclude_unset=True)

    for field, new_val in update_data.items():
        if field == "name" and new_val:
            new_val = new_val.strip()
        if field == "description" and new_val:
            new_val = new_val.strip()

        old_val = getattr(pack, field)
        if str(old_val) != str(new_val):
            changes[field] = {"old": old_val, "new": new_val}
            setattr(pack, field, new_val)

    if changes:
        pack.updated_at = utcnow()
        add_platform_audit(
            db,
            platform_user_id=admin.id,
            action="minute_pack.update",
            details={
                "minute_pack_id": pack.id,
                "changes": changes,
            },
            ip_address=client_ip(request),
        )
        await db.commit()
        await db.refresh(pack)

    return MinutePackResponse.model_validate(pack)


@router.delete(
    "/{id}",
    summary="Soft-delete a minute pack (Super Admin)",
)
async def delete_minute_pack(
    id: str,
    request: Request,
    db: DbSession,
    admin: SuperAdmin,
) -> dict[str, Any]:
    """
    Soft-delete a minute pack.

    HARD RULE: Soft delete only (deleted_at).
    If a pack has historical purchases or active grants, foreign key references
    from `minute_pack_transactions` and `minute_grants` are preserved.
    The pack is removed from tenant purchase discovery but remains readable
    for historical reporting and audit logs.
    """
    pack = (await db.execute(select(MinutePack).where(MinutePack.id == id))).scalar_one_or_none()
    if pack is None or pack.deleted_at is not None:
        raise NotFoundError(f"Minute pack '{id}' not found", code="MINUTE_PACK_NOT_FOUND")

    pack.deleted_at = utcnow()
    pack.is_active = False
    pack.updated_at = utcnow()

    add_platform_audit(
        db,
        platform_user_id=admin.id,
        action="minute_pack.delete",
        details={
            "minute_pack_id": pack.id,
            "name": pack.name,
            "deleted_at": pack.deleted_at.isoformat(),
        },
        ip_address=client_ip(request),
    )

    await db.commit()
    return {"message": f"Minute pack '{pack.name}' has been soft-deleted", "id": pack.id}
