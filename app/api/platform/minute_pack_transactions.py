"""
Super Admin Minute Pack Transactions Endpoint (/api/platform/minute-pack-transactions).

What this file does / Why it lives here:
Provides platform-level visibility into all minute pack purchase transactions across
all organizations for platform administrators. Enables filtering by tenant organization_id,
transaction status, and date range, with strict Super Admin RBAC.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app.api.deps import DbSession, require_super_admin
from app.models.enums import MinutePackTransactionStatus
from app.models.minute_pack_transaction import MinutePackTransaction
from app.schemas.minute_pack import MinutePackTransactionResponse

router = APIRouter(
    prefix="/minute-pack-transactions",
    tags=["Minute Pack Transactions (Super Admin)"],
    dependencies=[Depends(require_super_admin)],
)


@router.get(
    "",
    response_model=list[MinutePackTransactionResponse],
    summary="List all minute pack transactions across tenants (Super Admin)",
)
async def list_all_minute_pack_transactions(
    db: DbSession,
    organization_id: Annotated[str | None, Query(description="Filter by organization ID")] = None,
    status: Annotated[MinutePackTransactionStatus | None, Query(description="Filter by transaction status")] = None,
    start_date: Annotated[datetime | None, Query(description="Filter transactions created on or after UTC datetime")] = None,
    end_date: Annotated[datetime | None, Query(description="Filter transactions created on or before UTC datetime")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[MinutePackTransactionResponse]:
    """
    Paginated list of minute pack transactions across all tenants.
    Filters: organization_id, status, start_date, end_date. Ordered newest first.
    """
    stmt = select(MinutePackTransaction)

    if organization_id:
        stmt = stmt.where(MinutePackTransaction.organization_id == organization_id)
    if status:
        stmt = stmt.where(MinutePackTransaction.status == status)
    if start_date:
        stmt = stmt.where(MinutePackTransaction.created_at >= start_date)
    if end_date:
        stmt = stmt.where(MinutePackTransaction.created_at <= end_date)

    stmt = stmt.order_by(MinutePackTransaction.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
    txs = (await db.execute(stmt)).scalars().all()
    return [MinutePackTransactionResponse.model_validate(t) for t in txs]
