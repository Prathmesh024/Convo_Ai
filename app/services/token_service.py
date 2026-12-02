"""
Token lifecycle on top of ``app.core.security``.

* Refresh tokens are ROTATED: each refresh token's ``jti`` lives in Redis and
  is deleted atomically when used. Presenting an already-used refresh token is
  treated as theft — every refresh session of that user is revoked.
* Logout blacklists the access token's ``jti`` for its remaining lifetime
  (Section 10.5).
* Revocation checks fail CLOSED: if Redis is unreachable, the request is
  rejected with 503 rather than accepting a possibly-revoked token.
"""

import logging
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import settings
from app.core.exceptions import AuthenticationError, ServiceUnavailableError
from app.core.security import (
    TokenClaims,
    create_org_access_token,
    create_org_refresh_token,
    decode_token,
)
from app.redis_client import global_key, org_key

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str
    refresh_token: str
    access_expires_in: int
    refresh_expires_in: int


class TokenService:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    @staticmethod
    def _refresh_key(organization_id: str, user_id: str, jti: str) -> str:
        return org_key(organization_id, "refresh", user_id, jti)

    @staticmethod
    def _blacklist_key(claims: TokenClaims) -> str:
        if claims.panel == "platform":
            return global_key("platform", "jwt_blacklist", claims.jti)
        assert claims.organization_id is not None
        return org_key(claims.organization_id, "jwt_blacklist", claims.jti)

    async def issue_org_tokens(self, *, user_id: str, organization_id: str, role: str) -> TokenPair:
        access, access_claims = create_org_access_token(user_id=user_id, organization_id=organization_id, role=role)
        refresh, refresh_claims = create_org_refresh_token(user_id=user_id, organization_id=organization_id, role=role)
        try:
            await self._redis.set(
                self._refresh_key(organization_id, user_id, refresh_claims.jti),
                "1",
                ex=max(1, refresh_claims.expires_at - refresh_claims.issued_at),
            )
        except RedisError as exc:
            raise ServiceUnavailableError("Session store unavailable") from exc
        return TokenPair(
            access_token=access,
            refresh_token=refresh,
            access_expires_in=access_claims.expires_at - access_claims.issued_at,
            refresh_expires_in=refresh_claims.expires_at - refresh_claims.issued_at,
        )

    async def consume_refresh_token(self, refresh_token: str) -> TokenClaims:
        """Validate and burn a refresh token; returns its claims for re-issuing."""
        claims = decode_token(refresh_token, panel="org", token_type="refresh")
        assert claims.organization_id is not None
        try:
            deleted = await self._redis.delete(self._refresh_key(claims.organization_id, claims.subject, claims.jti))
        except RedisError as exc:
            raise ServiceUnavailableError("Session store unavailable") from exc
        if not deleted:
            logger.warning("Refresh token reuse detected; revoking all sessions", extra={"user_id": claims.subject})
            await self.revoke_all_refresh_tokens(claims.organization_id, claims.subject)
            raise AuthenticationError("Refresh token is no longer valid", code="REFRESH_TOKEN_REUSED")
        return claims

    async def revoke_refresh_token(self, refresh_token: str, *, expected_user_id: str) -> None:
        try:
            claims = decode_token(refresh_token, panel="org", token_type="refresh")
        except AuthenticationError:
            return  # Already expired/invalid: nothing to revoke.
        if claims.subject != expected_user_id or claims.organization_id is None:
            return
        try:
            await self._redis.delete(self._refresh_key(claims.organization_id, claims.subject, claims.jti))
        except RedisError as exc:
            raise ServiceUnavailableError("Session store unavailable") from exc

    async def revoke_all_refresh_tokens(self, organization_id: str, user_id: str) -> int:
        pattern = self._refresh_key(organization_id, user_id, "*")
        removed = 0
        try:
            async for key in self._redis.scan_iter(match=pattern, count=200):
                removed += await self._redis.delete(key)
        except RedisError as exc:
            raise ServiceUnavailableError("Session store unavailable") from exc
        return removed

    async def blacklist(self, claims: TokenClaims) -> None:
        ttl = claims.remaining_seconds
        if ttl <= 0:
            return
        try:
            await self._redis.set(self._blacklist_key(claims), "1", ex=ttl)
        except RedisError as exc:
            raise ServiceUnavailableError("Session store unavailable") from exc

    async def ensure_not_revoked(self, claims: TokenClaims) -> None:
        try:
            revoked = await self._redis.exists(self._blacklist_key(claims))
        except RedisError as exc:
            raise ServiceUnavailableError("Session store unavailable") from exc
        if revoked:
            raise AuthenticationError("Token has been revoked", code="TOKEN_REVOKED")

    @staticmethod
    def refresh_ttl_seconds() -> int:
        return settings.JWT_REFRESH_EXPIRE_DAYS * 86_400
