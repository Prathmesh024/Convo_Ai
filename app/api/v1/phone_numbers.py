"""Organization phone numbers management endpoints (/api/v1/phone-numbers)."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import func, select

from app.api.deps import CurrentUser, DbSession, require_org_admin
from app.core.exceptions import ConflictError, NotFoundError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models import Agent, Campaign, PhoneNumber, User
from app.models.enums import CampaignStatus
from app.schemas.common import MessageResponse
from app.schemas.phone_number import (
    PhoneNumberCreateRequest,
    PhoneNumberResponse,
    PhoneNumberUpdateRequest,
)

router = APIRouter(prefix="/phone-numbers", tags=["Phone Numbers"])

AdminUser = Annotated[User, Depends(require_org_admin)]


# ── Helpers ──────────────────────────────────────────────────────────────────


def _build_phone_response(pn: PhoneNumber) -> PhoneNumberResponse:
    """Format ORM model into response schema (never exposes carrier credentials)."""
    return PhoneNumberResponse(
        id=pn.id,
        organization_id=pn.organization_id,
        number=pn.number,
        provider=pn.provider,
        provider_sid=pn.provider_sid,
        agent_id=pn.agent_id,
        direction=pn.direction,
        is_active=pn.is_active,
        created_at=pn.created_at,
    )


# ── Endpoints ────────────────────────────────────────────────────────────────


@router.get("", response_model=list[PhoneNumberResponse], summary="List organization phone numbers")
async def list_phone_numbers(
    current_user: CurrentUser,
    db: DbSession,
) -> list[PhoneNumberResponse]:
    """List all phone numbers belonging to the caller's organization."""
    stmt = (
        select(PhoneNumber)
        .where(PhoneNumber.organization_id == current_user.organization_id)
        .order_by(PhoneNumber.created_at.desc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [_build_phone_response(pn) for pn in rows]


@router.post(
    "",
    response_model=PhoneNumberResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a phone number",
)
async def create_phone_number(
    payload: PhoneNumberCreateRequest,
    current_user: AdminUser,
    request: Request,
    db: DbSession,
) -> PhoneNumberResponse:
    """Register an E.164 phone number. Number must be globally unique across all organizations."""
    # 1. Global uniqueness check
    existing = (await db.execute(select(PhoneNumber).where(PhoneNumber.number == payload.number))).scalar_one_or_none()
    if existing is not None:
        raise ConflictError(
            f"Phone number '{payload.number}' is already registered",
            code="PHONE_NUMBER_ALREADY_EXISTS",
        )

    # 2. Agent validation if provided: must belong to caller's org and not soft-deleted
    if payload.agent_id is not None:
        agent = (
            await db.execute(
                select(Agent).where(
                    Agent.id == payload.agent_id,
                    Agent.organization_id == current_user.organization_id,
                    Agent.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if agent is None:
            raise NotFoundError(
                f"Agent '{payload.agent_id}' not found in your organization",
                code="AGENT_NOT_FOUND",
            )

    now = utcnow()
    phone_number = PhoneNumber(
        id=new_id(),
        organization_id=current_user.organization_id,
        number=payload.number,
        provider=payload.provider,
        provider_sid=payload.provider_sid,
        agent_id=payload.agent_id,
        direction=payload.direction,
        is_active=True,
        created_at=now,
    )
    db.add(phone_number)

    # Middleware audit logging pattern
    request.state.audit_action = "phone_number.create"
    request.state.audit_resource = ("phone_number", phone_number.id)
    request.state.audit_changes = {
        "number": phone_number.number,
        "provider": phone_number.provider.value,
        "direction": phone_number.direction.value,
        "agent_id": phone_number.agent_id,
    }

    await db.commit()
    await db.refresh(phone_number)

    return _build_phone_response(phone_number)


@router.patch("/{id}", response_model=PhoneNumberResponse, summary="Update a phone number")
async def update_phone_number(
    id: str,
    payload: PhoneNumberUpdateRequest,
    current_user: AdminUser,
    request: Request,
    db: DbSession,
) -> PhoneNumberResponse:
    """Update phone number attributes: assign/unassign agent, change direction, or toggle active state."""
    stmt = select(PhoneNumber).where(
        PhoneNumber.id == id,
        PhoneNumber.organization_id == current_user.organization_id,
    )
    phone_number = (await db.execute(stmt)).scalar_one_or_none()
    if phone_number is None:
        raise NotFoundError(f"Phone number '{id}' not found", code="PHONE_NUMBER_NOT_FOUND")

    changes: dict[str, dict[str, Any]] = {}

    # Assign or unassign agent
    update_data = payload.model_dump(exclude_unset=True)
    if "agent_id" in update_data:
        target_agent_id = update_data["agent_id"]
        if target_agent_id is not None:
            agent = (
                await db.execute(
                    select(Agent).where(
                        Agent.id == target_agent_id,
                        Agent.organization_id == current_user.organization_id,
                        Agent.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if agent is None:
                raise NotFoundError(
                    f"Agent '{target_agent_id}' not found in your organization",
                    code="AGENT_NOT_FOUND",
                )
        if phone_number.agent_id != target_agent_id:
            changes["agent_id"] = {"old": phone_number.agent_id, "new": target_agent_id}
            phone_number.agent_id = target_agent_id

    if payload.direction is not None and payload.direction != phone_number.direction:
        changes["direction"] = {"old": phone_number.direction.value, "new": payload.direction.value}
        phone_number.direction = payload.direction

    if payload.is_active is not None and payload.is_active != phone_number.is_active:
        changes["is_active"] = {"old": phone_number.is_active, "new": payload.is_active}
        phone_number.is_active = payload.is_active

    request.state.audit_action = "phone_number.update"
    request.state.audit_resource = ("phone_number", phone_number.id)
    request.state.audit_changes = changes

    await db.commit()
    await db.refresh(phone_number)

    return _build_phone_response(phone_number)


@router.delete("/{id}", response_model=MessageResponse, summary="Delete a phone number")
async def delete_phone_number(
    id: str,
    current_user: AdminUser,
    request: Request,
    db: DbSession,
) -> MessageResponse:
    """Delete a phone number. Blocked if attached to a running, paused, or scheduled campaign."""
    stmt = select(PhoneNumber).where(
        PhoneNumber.id == id,
        PhoneNumber.organization_id == current_user.organization_id,
    )
    phone_number = (await db.execute(stmt)).scalar_one_or_none()
    if phone_number is None:
        raise NotFoundError(f"Phone number '{id}' not found", code="PHONE_NUMBER_NOT_FOUND")

    # Block DELETE if referenced by an active/scheduled campaign
    campaign_stmt = select(func.count(Campaign.id)).where(
        Campaign.phone_number_id == id,
        Campaign.status.in_([CampaignStatus.RUNNING, CampaignStatus.PAUSED, CampaignStatus.SCHEDULED]),
    )
    active_campaigns = (await db.execute(campaign_stmt)).scalar() or 0
    if active_campaigns > 0:
        raise ConflictError(
            f"Cannot delete phone number '{phone_number.number}': it is attached to {active_campaigns} "
            "running, paused, or scheduled campaign(s).",
            code="PHONE_NUMBER_IN_USE_BY_CAMPAIGN",
        )

    num_str = phone_number.number
    await db.delete(phone_number)

    request.state.audit_action = "phone_number.delete"
    request.state.audit_resource = ("phone_number", id)
    request.state.audit_changes = {"number": num_str}

    await db.commit()

    return MessageResponse(message=f"Phone number '{num_str}' deleted successfully")
