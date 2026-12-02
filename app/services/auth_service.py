"""
Authentication flows.

Org users (customers) — passwordless email OTP
    Register : start_registration()   → OTP email → complete_registration() creates
               organization + ADMIN user + trial subscription in ONE transaction.
               Nothing is written to PostgreSQL until the email is proven.
    Login    : request_login_otp()    → OTP email → verify_login_otp() → token pair.
               The request step answers identically whether or not the account
               exists (no user enumeration); email is sent in the background so
               response timing does not leak it either.
    Refresh  : rotating refresh tokens with reuse detection.
    Logout   : access-token blacklist + refresh-token revocation.

Platform admins (Super Admin panel) — password + separate JWT secret
    platform_login(): bcrypt verification with constant-time behaviour for
    unknown emails and a per-email lockout after repeated failures.
"""

import json
import logging
import re
import secrets
from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.config import settings
from app.core.exceptions import (
    AppError,
    AuthenticationError,
    ConflictError,
    PermissionDeniedError,
    RateLimitedError,
    ServiceUnavailableError,
)
from app.core.ids import new_id
from app.core.security import TokenClaims, create_platform_access_token, sha256_hex, verify_password
from app.core.time import utcnow
from app.models import Organization, Plan, PlatformUser, Role, User
from app.models.enums import OrganizationStatus, SystemRole, UserStatus
from app.redis_client import global_key
from app.services.audit_service import add_org_audit, add_platform_audit
from app.services.billing_service import build_trial_subscription
from app.services.email_service import EmailDeliveryError, email_service
from app.services.otp_service import PURPOSE_LABELS, OtpIssueResult, OtpPurpose, OtpService, normalize_email
from app.services.token_service import TokenPair, TokenService

logger = logging.getLogger(__name__)

PLATFORM_LOGIN_MAX_FAILURES = 5
PLATFORM_LOGIN_LOCKOUT_SECONDS = 900


@dataclass(frozen=True, slots=True)
class OtpDelivery:
    """An OTP that still has to be emailed (scheduled as a background task)."""

    email: str
    code: str
    purpose: OtpPurpose
    recipient_name: str | None


@dataclass(frozen=True, slots=True)
class OrgSession:
    user: User
    organization: Organization
    tokens: TokenPair


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return (slug or "org")[:80]


async def deliver_otp(delivery: OtpDelivery, redis: Redis) -> None:
    """Background task: send an OTP email; on failure, free the address to retry at once."""
    try:
        await email_service.send_otp(
            to_email=delivery.email,
            code=delivery.code,
            purpose_label=PURPOSE_LABELS[delivery.purpose],
            recipient_name=delivery.recipient_name,
        )
    except EmailDeliveryError:
        logger.exception("OTP email delivery failed", extra={"purpose": delivery.purpose.value})
        await OtpService(redis).revoke(delivery.email, delivery.purpose)


class AuthService:
    def __init__(self, db: AsyncSession, redis: Redis) -> None:
        self._db = db
        self._redis = redis
        self._otp = OtpService(redis)
        self._tokens = TokenService(redis)

    # ── Registration ────────────────────────────────────────────────────────

    @staticmethod
    def _pending_registration_key(email: str) -> str:
        return global_key("registration", sha256_hex(normalize_email(email))[:32])

    async def _email_registered(self, email: str) -> bool:
        result = await self._db.execute(select(User.id).where(User.email == email))
        return result.scalar_one_or_none() is not None

    async def start_registration(self, *, organization_name: str, full_name: str, email: str) -> OtpIssueResult:
        email = normalize_email(email)
        if await self._email_registered(email):
            raise ConflictError(
                "An account with this email already exists. Sign in instead.", code="EMAIL_ALREADY_REGISTERED"
            )
        code, result = await self._otp.issue(email, OtpPurpose.REGISTER)
        await self._redis.set(
            self._pending_registration_key(email),
            json.dumps({"organization_name": organization_name, "full_name": full_name}),
            ex=settings.OTP_TTL_SECONDS,
        )
        try:
            await email_service.send_otp(
                to_email=email,
                code=code,
                purpose_label=PURPOSE_LABELS[OtpPurpose.REGISTER],
                recipient_name=full_name,
            )
        except EmailDeliveryError as exc:
            logger.exception("Registration OTP email failed")
            await self._otp.revoke(email, OtpPurpose.REGISTER)
            await self._redis.delete(self._pending_registration_key(email))
            raise ServiceUnavailableError(
                "We couldn't send the verification email. Please try again.", code="EMAIL_DELIVERY_FAILED"
            ) from exc
        return result

    async def _unique_slug(self, organization_name: str) -> str:
        base = slugify(organization_name)
        candidate = base
        for _ in range(5):
            exists = await self._db.execute(select(Organization.id).where(Organization.slug == candidate))
            if exists.scalar_one_or_none() is None:
                return candidate
            candidate = f"{base}-{secrets.token_hex(3)}"
        return f"{base}-{new_id()[-8:]}"

    async def complete_registration(self, *, email: str, code: str, ip_address: str | None) -> OrgSession:
        email = normalize_email(email)
        await self._otp.verify(email, OtpPurpose.REGISTER, code)
        raw = await self._redis.getdel(self._pending_registration_key(email))
        if raw is None:
            raise AppError("Registration session expired. Please start again.", code="REGISTRATION_EXPIRED")
        pending = json.loads(raw)

        plan = (
            await self._db.execute(
                select(Plan).where(Plan.name == settings.DEFAULT_TRIAL_PLAN_NAME, Plan.is_active.is_(True))
            )
        ).scalar_one_or_none()
        admin_role = (
            await self._db.execute(
                select(Role).where(Role.organization_id.is_(None), Role.name == SystemRole.ADMIN.value)
            )
        ).scalar_one_or_none()
        if plan is None or admin_role is None:
            logger.error("Registration impossible: trial plan or ADMIN role missing. Run scripts/seed.py")
            raise ServiceUnavailableError("Sign-up is temporarily unavailable.", code="PLATFORM_NOT_INITIALIZED")

        now = utcnow()
        organization = Organization(
            id=new_id(),
            name=pending["organization_name"],
            slug=await self._unique_slug(pending["organization_name"]),
            timezone=settings.DEFAULT_TIMEZONE,
            status=OrganizationStatus.TRIAL,
        )
        user = User(
            id=new_id(),
            organization_id=organization.id,
            email=email,
            full_name=pending["full_name"],
            role_id=admin_role.id,
            status=UserStatus.ACTIVE,
            last_login_at=now,
        )
        self._db.add_all([organization, user, build_trial_subscription(organization_id=organization.id, plan=plan)])
        add_org_audit(
            self._db,
            organization_id=organization.id,
            user_id=user.id,
            action="organization.register",
            resource_type="organization",
            resource_id=organization.id,
            changes={"plan": plan.name},
            ip_address=ip_address,
        )
        try:
            await self._db.commit()
        except IntegrityError as exc:
            await self._db.rollback()
            raise ConflictError("An account with this email already exists.", code="EMAIL_ALREADY_REGISTERED") from exc

        user.organization = organization
        user.role = admin_role
        tokens = await self._tokens.issue_org_tokens(
            user_id=user.id, organization_id=organization.id, role=admin_role.name
        )
        return OrgSession(user=user, organization=organization, tokens=tokens)

    # ── Login ───────────────────────────────────────────────────────────────

    async def _load_user_by_email(self, email: str) -> User | None:
        result = await self._db.execute(
            select(User).options(joinedload(User.organization), joinedload(User.role)).where(User.email == email)
        )
        return result.scalar_one_or_none()

    async def request_login_otp(self, *, email: str) -> tuple[OtpIssueResult, OtpDelivery | None]:
        """Rate limits apply to every address; a code is only emailed to eligible accounts."""
        email = normalize_email(email)
        user = await self._load_user_by_email(email)
        code, result = await self._otp.issue(email, OtpPurpose.LOGIN)
        eligible = user is not None and user.status != UserStatus.DISABLED and user.organization.is_operational
        if not eligible:
            await self._otp.discard_code(email, OtpPurpose.LOGIN)
            return result, None
        assert user is not None
        return result, OtpDelivery(email=email, code=code, purpose=OtpPurpose.LOGIN, recipient_name=user.full_name)

    async def verify_login_otp(self, *, email: str, code: str, ip_address: str | None) -> OrgSession:
        email = normalize_email(email)
        await self._otp.verify(email, OtpPurpose.LOGIN, code)
        user = await self._load_user_by_email(email)
        if user is None or user.status == UserStatus.DISABLED or user.role is None:
            raise AuthenticationError("This account cannot sign in.", code="ACCOUNT_DISABLED")
        if not user.organization.is_operational:
            raise PermissionDeniedError("Your organization is suspended.", code="ORGANIZATION_SUSPENDED")
        if user.status == UserStatus.INVITED:
            user.status = UserStatus.ACTIVE  # Invite accepted: the email is now proven.
        user.last_login_at = utcnow()
        add_org_audit(
            self._db,
            organization_id=user.organization_id,
            user_id=user.id,
            action="auth.login",
            resource_type="user",
            resource_id=user.id,
            changes={"method": "email_otp"},
            ip_address=ip_address,
        )
        await self._db.commit()
        tokens = await self._tokens.issue_org_tokens(
            user_id=user.id, organization_id=user.organization_id, role=user.role.name
        )
        return OrgSession(user=user, organization=user.organization, tokens=tokens)

    # ── Session management ─────────────────────────────────────────────────

    async def refresh(self, *, refresh_token: str) -> TokenPair:
        claims = await self._tokens.consume_refresh_token(refresh_token)
        result = await self._db.execute(
            select(User)
            .options(joinedload(User.organization), joinedload(User.role))
            .where(User.id == claims.subject, User.organization_id == claims.organization_id)
        )
        user = result.scalar_one_or_none()
        if user is None or user.status != UserStatus.ACTIVE or user.role is None:
            raise AuthenticationError("This account cannot sign in.", code="ACCOUNT_DISABLED")
        if not user.organization.is_operational:
            raise PermissionDeniedError("Your organization is suspended.", code="ORGANIZATION_SUSPENDED")
        # Re-read the role so permission changes take effect on the next token.
        return await self._tokens.issue_org_tokens(
            user_id=user.id, organization_id=user.organization_id, role=user.role.name
        )

    async def logout(self, *, access_claims: TokenClaims, refresh_token: str | None) -> None:
        await self._tokens.blacklist(access_claims)
        if refresh_token:
            await self._tokens.revoke_refresh_token(refresh_token, expected_user_id=access_claims.subject)

    # ── Platform (Super Admin) ─────────────────────────────────────────────

    @staticmethod
    def _platform_failures_key(email: str) -> str:
        return global_key("platform_login_failures", sha256_hex(email)[:32])

    async def platform_login(
        self, *, email: str, password: str, ip_address: str | None
    ) -> tuple[PlatformUser, str, TokenClaims]:
        email = normalize_email(email)
        failures_key = self._platform_failures_key(email)
        failures = int(await self._redis.get(failures_key) or 0)
        if failures >= PLATFORM_LOGIN_MAX_FAILURES:
            raise RateLimitedError(
                "Too many failed sign-in attempts. Try again later.",
                code="LOGIN_LOCKED",
                retry_after_seconds=max(1, await self._redis.ttl(failures_key)),
            )

        platform_user = (
            await self._db.execute(select(PlatformUser).where(PlatformUser.email == email))
        ).scalar_one_or_none()
        password_ok = await verify_password(password, platform_user.password_hash if platform_user else None)
        if platform_user is None or not password_ok or not platform_user.is_active:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(failures_key)
                pipe.expire(failures_key, PLATFORM_LOGIN_LOCKOUT_SECONDS)
                await pipe.execute()
            raise AuthenticationError("Invalid email or password.", code="INVALID_CREDENTIALS")

        await self._redis.delete(failures_key)
        platform_user.last_login_at = utcnow()
        add_platform_audit(self._db, platform_user_id=platform_user.id, action="platform.login", ip_address=ip_address)
        await self._db.commit()
        token, claims = create_platform_access_token(
            platform_user_id=platform_user.id, role=platform_user.platform_role.value
        )
        return platform_user, token, claims

    async def platform_logout(self, *, claims: TokenClaims) -> None:
        await self._tokens.blacklist(claims)
