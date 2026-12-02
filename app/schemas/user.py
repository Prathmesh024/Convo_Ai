"""User management request and response schemas (/api/v1/users)."""

from datetime import datetime

from pydantic import EmailStr, Field

from app.models.enums import SystemRole, UserStatus
from app.schemas.common import APIModel


class UserInviteRequest(APIModel):
    """Payload to invite a new team member to the organization."""

    email: EmailStr
    full_name: str = Field(..., min_length=1, max_length=255, description="Full name of invited user")
    role: SystemRole = Field(default=SystemRole.VIEWER, description="Assigned system role (ADMIN/MANAGER/VIEWER)")


class UserUpdateRequest(APIModel):
    """Payload to update an organization user."""

    full_name: str | None = Field(default=None, min_length=1, max_length=255)
    role: SystemRole | None = Field(default=None, description="System role to assign")
    status: UserStatus | None = Field(default=None, description="User status (ACTIVE or DISABLED)")
    is_active: bool | None = Field(default=None, description="Convenience toggle mapping to ACTIVE/DISABLED")


class UserResponse(APIModel):
    """User representation for organization team listing."""

    id: str
    organization_id: str
    email: str
    full_name: str
    role_id: str | None = None
    role_name: str | None = None
    status: UserStatus
    last_login_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
