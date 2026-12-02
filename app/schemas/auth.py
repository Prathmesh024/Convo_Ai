"""Auth schemas for the Org panel (email OTP) and the Super Admin panel (password)."""

from datetime import datetime
from typing import Annotated, Any

from pydantic import EmailStr, Field, StringConstraints, field_validator

from app.config import settings
from app.models.enums import OrganizationStatus, PlatformRole, UserStatus
from app.schemas.common import APIModel

OtpCode = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9]{4,10}$")]
PersonName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=255)]
OrgName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=255)]


class _EmailMixin(APIModel):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def _lowercase(cls, value: str) -> str:
        return value.strip().lower()


# ── Requests ────────────────────────────────────────────────────────────────


class RegisterRequest(_EmailMixin):
    organization_name: OrgName
    full_name: PersonName


class OtpVerifyRequest(_EmailMixin):
    otp: OtpCode


class LoginOtpRequest(_EmailMixin):
    pass


class RefreshRequest(APIModel):
    refresh_token: str | None = Field(
        default=None,
        min_length=20,
        description="Refresh token (optional when sent automatically via httpOnly cookie).",
    )


class LogoutRequest(APIModel):
    refresh_token: str | None = Field(default=None, description="Also revoke this refresh token (recommended).")


class PlatformLoginRequest(_EmailMixin):
    password: str = Field(min_length=8, max_length=72)  # bcrypt ignores bytes beyond 72


# ── Responses ───────────────────────────────────────────────────────────────


class OtpSentResponse(APIModel):
    message: str
    expires_in_seconds: int
    resend_after_seconds: int
    otp_length: int = settings.OTP_LENGTH


class TokenPairResponse(APIModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_expires_in: int


class OrganizationSummary(APIModel):
    id: str
    name: str
    slug: str
    status: OrganizationStatus
    timezone: str


class RoleSummary(APIModel):
    id: str
    name: str
    permissions: dict[str, Any]


class UserProfile(APIModel):
    id: str
    email: str
    full_name: str
    status: UserStatus
    last_login_at: datetime | None
    created_at: datetime
    organization: OrganizationSummary
    role: RoleSummary | None


class AuthResponse(APIModel):
    tokens: TokenPairResponse
    user: UserProfile


class PlatformUserProfile(APIModel):
    id: str
    email: str
    full_name: str
    platform_role: PlatformRole
    is_active: bool
    last_login_at: datetime | None


class PlatformTokenResponse(APIModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: PlatformUserProfile
