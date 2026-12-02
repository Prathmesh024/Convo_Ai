"""
Shared FastAPI dependencies: authentication (two JWT systems), RBAC, tenancy,
rate limiting, and service wiring.

Every org-scoped route depends on :func:`get_current_org_user`, which also
stamps ``request.state.organization_id`` / ``user_id`` for the audit
middleware. Tenant isolation rule: queries MUST filter by
``current_user.organization_id`` — never by an org ID taken from the request.
"""

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.config import settings
from app.core.exceptions import AuthenticationError, PermissionDeniedError, RateLimitedError
from app.core.security import TokenClaims, decode_token
from app.database import get_db
from app.models import Organization, PlatformUser, User
from app.models.enums import PlatformRole, SystemRole, UserStatus
from app.redis_client import get_redis, global_key, org_key
from app.services.auth_service import AuthService
from app.services.rate_limiter import SlidingWindowRateLimiter
from app.services.token_service import TokenService

DbSession = Annotated[AsyncSession, Depends(get_db)]
RedisClient = Annotated[Redis, Depends(get_redis)]

# Two separate bearer schemes so Swagger shows two independent "Authorize" slots.
_org_bearer = HTTPBearer(auto_error=False, scheme_name="OrgPanelBearer", description="Org panel access token")
_platform_bearer = HTTPBearer(
    auto_error=False, scheme_name="PlatformPanelBearer", description="Super Admin access token"
)


def client_ip(request: Request) -> str | None:
    """Client address. Behind Nginx, run uvicorn with --proxy-headers so this is the real IP."""
    return request.client.host if request.client else None


# ── Services ────────────────────────────────────────────────────────────────


def get_auth_service(db: DbSession, redis: RedisClient) -> AuthService:
    return AuthService(db, redis)


def get_token_service(redis: RedisClient) -> TokenService:
    return TokenService(redis)


# ── Rate limiting ───────────────────────────────────────────────────────────


async def _enforce(redis: Redis, key: str, limit: int) -> None:
    result = await SlidingWindowRateLimiter(redis).hit(key, limit=limit, window_seconds=60)
    if not result.allowed:
        raise RateLimitedError("Too many requests. Slow down.", retry_after_seconds=result.retry_after_seconds)


async def auth_rate_limit(request: Request, redis: RedisClient) -> None:
    """100 req/min per client IP on auth endpoints (Section 10.6)."""
    ip = client_ip(request) or "unknown"
    await _enforce(redis, global_key("ratelimit", "auth", ip.replace(":", "_")), settings.RATE_LIMIT_AUTH_PER_MINUTE)


# ── Org panel (System 1) ────────────────────────────────────────────────────

ACCESS_TOKEN_COOKIE = "access_token"
REFRESH_TOKEN_COOKIE = "refresh_token"


async def get_current_org_claims(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_org_bearer)],
    tokens: Annotated[TokenService, Depends(get_token_service)],
) -> TokenClaims:
    raw_token: str | None = None
    if credentials is not None and credentials.scheme.lower() == "bearer":
        raw_token = credentials.credentials
    else:
        raw_token = request.cookies.get(ACCESS_TOKEN_COOKIE)

    if not raw_token:
        raise AuthenticationError()
    claims = decode_token(raw_token, panel="org", token_type="access")
    await tokens.ensure_not_revoked(claims)
    return claims


async def get_current_org_user(
    request: Request,
    claims: Annotated[TokenClaims, Depends(get_current_org_claims)],
    db: DbSession,
) -> User:
    """Validates the org JWT, the user (ACTIVE) and the organization (ACTIVE/TRIAL)."""
    result = await db.execute(
        select(User)
        .options(joinedload(User.organization), joinedload(User.role))
        .where(User.id == claims.subject, User.organization_id == claims.organization_id)
    )
    user = result.scalar_one_or_none()
    if user is None or user.status != UserStatus.ACTIVE:
        raise AuthenticationError("Account is not active", code="ACCOUNT_DISABLED")
    if not user.organization.is_operational:
        raise PermissionDeniedError("Your organization is suspended.", code="ORGANIZATION_SUSPENDED")
    request.state.organization_id = user.organization_id
    request.state.user_id = user.id
    request.state.token_claims = claims
    return user


CurrentUser = Annotated[User, Depends(get_current_org_user)]


async def get_org_from_request(current_user: CurrentUser) -> Organization:
    """The caller's organization (already verified ACTIVE/TRIAL)."""
    return current_user.organization


CurrentOrg = Annotated[Organization, Depends(get_org_from_request)]


async def require_org_admin(current_user: CurrentUser) -> User:
    if current_user.role is None or current_user.role.name != SystemRole.ADMIN.value:
        raise PermissionDeniedError("Organization admin role required")
    return current_user


def require_permission(resource: str, action: str) -> Callable[[User], Awaitable[User]]:
    """RBAC guard driven by ``roles.permissions``: ``Depends(require_permission("agents", "write"))``."""

    async def dependency(current_user: CurrentUser) -> User:
        if current_user.role is None or not current_user.role.has_permission(resource, action):
            raise PermissionDeniedError(f"Missing permission: {resource}:{action}")
        return current_user

    return dependency


async def org_rate_limit(current_user: CurrentUser, redis: RedisClient) -> None:
    """1000 req/min per organization on /api/v1 (Section 10.6). Add to every org router."""
    await _enforce(redis, org_key(current_user.organization_id, "ratelimit", "api"), settings.RATE_LIMIT_API_PER_MINUTE)


# ── Super Admin panel (System 2) ────────────────────────────────────────────


async def get_current_platform_claims(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_platform_bearer)],
    tokens: Annotated[TokenService, Depends(get_token_service)],
) -> TokenClaims:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise AuthenticationError()
    claims = decode_token(credentials.credentials, panel="platform", token_type="access")
    await tokens.ensure_not_revoked(claims)
    return claims


async def get_current_platform_user(
    claims: Annotated[TokenClaims, Depends(get_current_platform_claims)],
    db: DbSession,
) -> PlatformUser:
    platform_user = await db.get(PlatformUser, claims.subject)
    if platform_user is None or not platform_user.is_active:
        raise AuthenticationError("Account is not active", code="ACCOUNT_DISABLED")
    return platform_user


CurrentPlatformUser = Annotated[PlatformUser, Depends(get_current_platform_user)]


async def require_super_admin(platform_user: CurrentPlatformUser) -> PlatformUser:
    if platform_user.platform_role != PlatformRole.SUPER_ADMIN:
        raise PermissionDeniedError("Super Admin role required")
    return platform_user
