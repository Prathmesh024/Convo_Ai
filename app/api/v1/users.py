"""Organization user / team management endpoints (/api/v1/users)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.api.deps import CurrentUser, DbSession, require_org_admin
from app.config import settings
from app.core.exceptions import ConflictError, NotFoundError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models import Role, User
from app.models.enums import SystemRole, UserStatus
from app.schemas.common import MessageResponse
from app.schemas.user import UserInviteRequest, UserResponse, UserUpdateRequest
from app.services.email_service import EmailMessage, email_service

router = APIRouter(prefix="/users", tags=["Users / Team"])

AdminUser = Annotated[User, Depends(require_org_admin)]


# ── Helpers ──────────────────────────────────────────────────────────────────


async def _resolve_system_role(db: DbSession, role_enum: SystemRole) -> Role:
    """Find the built-in system role by name."""
    stmt = select(Role).where(
        func.upper(Role.name) == role_enum.value.upper(),
        Role.organization_id.is_(None),
        Role.is_system.is_(True),
    )
    role = (await db.execute(stmt)).scalar_one_or_none()
    if role is None:
        raise NotFoundError(f"System role '{role_enum.value}' not found", code="ROLE_NOT_FOUND")
    return role


async def _count_active_admins(db: DbSession, organization_id: str) -> int:
    """Count non-disabled ADMIN users for the given organization."""
    stmt = (
        select(func.count(User.id))
        .join(Role, User.role_id == Role.id)
        .where(
            User.organization_id == organization_id,
            Role.name == SystemRole.ADMIN.value,
            User.status != UserStatus.DISABLED,
        )
    )
    return (await db.execute(stmt)).scalar() or 0


def _build_user_response(user: User, role_name: str | None = None) -> UserResponse:
    """Map ORM user to response schema."""
    resolved_role_name = role_name
    if resolved_role_name is None:
        try:
            resolved_role_name = user.role.name if user.role else None
        except Exception:
            resolved_role_name = None

    now = utcnow()
    return UserResponse(
        id=user.id,
        organization_id=user.organization_id,
        email=user.email,
        full_name=user.full_name,
        role_id=user.role_id,
        role_name=resolved_role_name,
        status=user.status,
        last_login_at=user.last_login_at,
        created_at=user.created_at or now,
        updated_at=user.updated_at or now,
    )




# ── Endpoints ────────────────────────────────────────────────────────────────


@router.get("", response_model=list[UserResponse], summary="List organization users")
async def list_users(current_user: CurrentUser, db: DbSession) -> list[UserResponse]:
    """List all team members in the caller's organization."""
    stmt = (
        select(User)
        .options(selectinload(User.role))
        .where(User.organization_id == current_user.organization_id)
        .order_by(User.created_at.asc())
    )
    users = (await db.execute(stmt)).scalars().all()
    return [_build_user_response(u) for u in users]


@router.post(
    "/invite",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Invite a new user to the organization",
)
async def invite_user(
    payload: UserInviteRequest,
    current_user: AdminUser,
    request: Request,
    db: DbSession,
) -> UserResponse:
    """Create a new user in INVITED status and send an invitation email."""
    clean_email = payload.email.strip().lower()

    # Email is globally unique
    existing_user = (await db.execute(select(User).where(User.email == clean_email))).scalar_one_or_none()
    if existing_user is not None:
        raise ConflictError(f"A user with email '{clean_email}' already exists", code="EMAIL_ALREADY_EXISTS")

    role = await _resolve_system_role(db, payload.role)

    new_user = User(
        id=new_id(),
        organization_id=current_user.organization_id,
        email=clean_email,
        full_name=payload.full_name.strip(),
        role_id=role.id,
        status=UserStatus.INVITED,
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(new_user)

    # Send invitation email telling user to sign in with passwordless OTP
    app_title = settings.APP_NAME
    org_name = current_user.organization.name if current_user.organization else "the team"
    email_msg = EmailMessage(
        to_email=clean_email,
        to_name=new_user.full_name,
        subject=f"You're invited to join {org_name} on {app_title}",
        html_body=f"""<!doctype html>
<html><body style="margin:0;padding:24px;background:#0F1116;font-family:Arial,Helvetica,sans-serif;">
  <table role="presentation" width="100%" style="max-width:480px;margin:0 auto;background:#171A21;border:1px solid #2A2F3B;border-radius:12px;">
    <tr><td style="padding:32px;color:#E8EAF0;">
      <div style="font-size:20px;font-weight:bold;color:#4FD8C0;margin-bottom:24px;">{app_title}</div>
      <p style="margin:0 0 16px;font-size:15px;">Hi {new_user.full_name},</p>
      <p style="margin:0 0 16px;font-size:15px;">You have been invited to join <strong>{org_name}</strong> as a <strong>{role.name}</strong> on {app_title}.</p>
      <p style="margin:0 0 16px;font-size:15px;">To get started, simply sign in with your email (<strong>{clean_email}</strong>) using your one-time verification code.</p>
    </td></tr>
  </table>
</body></html>""",
        text_body=(
            f"Hi {new_user.full_name},\n\n"
            f"You have been invited to join {org_name} as a {role.name} on {app_title}.\n\n"
            f"To get started, sign in with your email ({clean_email}) using your one-time verification code."
        ),
    )
    await email_service.send(email_msg)

    # Middleware audit logging pattern for v1 routes
    request.state.audit_action = "user.invite"
    request.state.audit_resource = ("user", new_user.id)
    request.state.audit_changes = {
        "email": clean_email,
        "full_name": new_user.full_name,
        "role": role.name,
        "status": UserStatus.INVITED.value,
    }

    await db.commit()
    await db.refresh(new_user)

    return _build_user_response(new_user, role_name=role.name)


@router.patch("/{id}", response_model=UserResponse, summary="Update an organization user")
async def update_user(
    id: str,
    payload: UserUpdateRequest,
    current_user: AdminUser,
    request: Request,
    db: DbSession,
) -> UserResponse:
    """Update user full name, role, or status (ACTIVE/DISABLED). Protects last ADMIN and self-demotion."""
    stmt = (
        select(User)
        .options(selectinload(User.role))
        .where(
            User.id == id,
            User.organization_id == current_user.organization_id,
        )
    )
    target_user = (await db.execute(stmt)).scalar_one_or_none()
    if target_user is None:
        raise NotFoundError(f"User '{id}' not found", code="USER_NOT_FOUND")

    is_self = target_user.id == current_user.id
    target_is_admin = target_user.role is not None and target_user.role.name == SystemRole.ADMIN.value

    # Determine desired status from either status or is_active fields
    desired_status: UserStatus | None = payload.status
    if desired_status is None and payload.is_active is not None:
        desired_status = UserStatus.ACTIVE if payload.is_active else UserStatus.DISABLED

    is_demoting = payload.role is not None and payload.role != SystemRole.ADMIN and target_is_admin
    is_deactivating = desired_status == UserStatus.DISABLED and target_user.status != UserStatus.DISABLED

    # 1. Self-protection: Admin cannot demote or deactivate themselves
    if is_self:
        if is_demoting:
            raise ConflictError("You cannot demote yourself from the ADMIN role", code="SELF_DEMOTION_FORBIDDEN")
        if is_deactivating:
            raise ConflictError("You cannot deactivate your own account", code="SELF_DEACTIVATION_FORBIDDEN")

    # 2. Last-admin protection: cannot demote or deactivate the last remaining active admin
    if target_is_admin and (is_demoting or is_deactivating):
        active_admin_count = await _count_active_admins(db, current_user.organization_id)
        if active_admin_count <= 1:
            raise ConflictError(
                "Cannot demote or deactivate the last remaining ADMIN of the organization",
                code="LAST_ADMIN_PROTECTED",
            )

    changes: dict[str, dict[str, str | None]] = {}

    if payload.full_name is not None and payload.full_name.strip() != target_user.full_name:
        changes["full_name"] = {"old": target_user.full_name, "new": payload.full_name.strip()}
        target_user.full_name = payload.full_name.strip()

    if payload.role is not None and (target_user.role is None or payload.role.value != target_user.role.name):
        new_role = await _resolve_system_role(db, payload.role)
        changes["role"] = {"old": target_user.role.name if target_user.role else None, "new": new_role.name}
        target_user.role_id = new_role.id
        target_user.role = new_role

    if desired_status is not None and desired_status != target_user.status:
        if desired_status not in (UserStatus.ACTIVE, UserStatus.DISABLED):
            raise ConflictError(
                f"Status can only be updated to ACTIVE or DISABLED (got '{desired_status.value}')",
                code="INVALID_STATUS",
            )
        changes["status"] = {"old": target_user.status.value, "new": desired_status.value}
        target_user.status = desired_status

    # Middleware audit logging pattern
    request.state.audit_action = "user.update"
    request.state.audit_resource = ("user", target_user.id)
    request.state.audit_changes = changes

    await db.commit()
    await db.refresh(target_user)

    return _build_user_response(target_user)


@router.delete("/{id}", response_model=MessageResponse, summary="Deactivate an organization user")
async def delete_user(
    id: str,
    current_user: AdminUser,
    request: Request,
    db: DbSession,
) -> MessageResponse:
    """Soft-deactivate an organization user by setting status to DISABLED."""
    stmt = (
        select(User)
        .options(selectinload(User.role))
        .where(
            User.id == id,
            User.organization_id == current_user.organization_id,
        )
    )
    target_user = (await db.execute(stmt)).scalar_one_or_none()
    if target_user is None:
        raise NotFoundError(f"User '{id}' not found", code="USER_NOT_FOUND")

    # 1. Self-deletion protection
    if target_user.id == current_user.id:
        raise ConflictError("You cannot delete your own account", code="SELF_DELETION_FORBIDDEN")

    # 2. Last-admin protection
    if target_user.role is not None and target_user.role.name == SystemRole.ADMIN.value:
        active_admin_count = await _count_active_admins(db, current_user.organization_id)
        if active_admin_count <= 1:
            raise ConflictError(
                "Cannot delete the last remaining ADMIN of the organization",
                code="LAST_ADMIN_PROTECTED",
            )

    prev_status = target_user.status
    target_user.status = UserStatus.DISABLED

    request.state.audit_action = "user.delete"
    request.state.audit_resource = ("user", target_user.id)
    request.state.audit_changes = {
        "status": {"old": prev_status.value, "new": UserStatus.DISABLED.value},
    }

    await db.commit()

    return MessageResponse(message=f"User '{target_user.email}' has been deactivated")
