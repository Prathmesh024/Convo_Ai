"""
Security primitives.

JWT — two systems that can never be confused (Section 4)
--------------------------------------------------------
============  ======================  ================  ==================
Token         Signing secret          ``aud``           ``panel``/``type``
============  ======================  ================  ==================
Org access    JWT_SECRET_KEY          vocai-org         org / access
Org refresh   JWT_REFRESH_SECRET_KEY  vocai-org         org / refresh
Platform      SUPER_ADMIN_JWT_SECRET  vocai-platform    platform / access
============  ======================  ================  ==================

A token minted for one row fails signature, audience or claim checks for every
other row, so an org token can never be replayed against the Super Admin API
and a refresh token can never be used as an access token.

Every token carries a ``jti`` so it can be revoked (logout blacklist, refresh
rotation) through Redis.

Passwords
---------
bcrypt (cost ``BCRYPT_ROUNDS``, default 12) takes ~250 ms of CPU per hash, so
hashing and verification run in a worker thread to keep the event loop free.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from typing import Any, Final, Literal

from cryptography.fernet import Fernet, InvalidToken
from jose import ExpiredSignatureError, JWTError, jwt
from passlib.context import CryptContext
from pydantic import SecretStr
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.core.exceptions import AuthenticationError
from app.core.ids import new_id
from app.core.time import to_epoch_seconds, utcnow

Panel = Literal["org", "platform"]
TokenType = Literal["access", "refresh"]

ORG_AUDIENCE: Final[str] = "vocai-org"
PLATFORM_AUDIENCE: Final[str] = "vocai-platform"
JWT_LEEWAY_SECONDS: Final[int] = 10  # Tolerated clock skew between API workers.
BCRYPT_MAX_PASSWORD_BYTES: Final[int] = 72  # bcrypt ignores everything after 72 bytes.

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=settings.BCRYPT_ROUNDS)


# ─────────────────────────────────────────────────────────────────────────────
# Passwords & API-key hashing (bcrypt)
# ─────────────────────────────────────────────────────────────────────────────


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    """A real bcrypt hash used to equalise timing when an account does not exist."""
    return _pwd_context.hash(secrets.token_urlsafe(16))


def _check_length(secret: str) -> None:
    if len(secret.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
        raise ValueError(f"Secret must be at most {BCRYPT_MAX_PASSWORD_BYTES} bytes")


async def hash_password(password: str) -> str:
    """bcrypt-hash a password (or an API key) without blocking the event loop."""
    _check_length(password)
    return await run_in_threadpool(_pwd_context.hash, password)


async def verify_password(password: str, password_hash: str | None) -> bool:
    """Constant-effort verification: a missing hash still costs one bcrypt round,
    so response time does not reveal whether an account exists."""
    if not password_hash or len(password.encode("utf-8")) > BCRYPT_MAX_PASSWORD_BYTES:
        await run_in_threadpool(_pwd_context.verify, "x", _dummy_hash())
        return False
    try:
        return await run_in_threadpool(_pwd_context.verify, password, password_hash)
    except (ValueError, TypeError):
        return False


# ─────────────────────────────────────────────────────────────────────────────
# JWT
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TokenClaims:
    """Verified claims of a Vocai JWT."""

    subject: str
    panel: Panel
    token_type: TokenType
    jti: str
    role: str
    issued_at: int
    expires_at: int
    organization_id: str | None = None

    @property
    def remaining_seconds(self) -> int:
        """Seconds until expiry (never negative); used as the blacklist TTL."""
        return max(0, self.expires_at - to_epoch_seconds(utcnow()))


def _signing_key(panel: Panel, token_type: TokenType) -> str:
    if panel == "platform":
        if token_type != "access":
            raise ValueError("Platform panel issues access tokens only")
        return settings.SUPER_ADMIN_JWT_SECRET.get_secret_value()
    if token_type == "refresh":
        return settings.JWT_REFRESH_SECRET_KEY.get_secret_value()
    return settings.JWT_SECRET_KEY.get_secret_value()


def _audience(panel: Panel) -> str:
    return PLATFORM_AUDIENCE if panel == "platform" else ORG_AUDIENCE


def create_token(
    *,
    subject: str,
    panel: Panel,
    token_type: TokenType,
    role: str,
    expires_in: timedelta,
    organization_id: str | None = None,
) -> tuple[str, TokenClaims]:
    """Sign a JWT and return it together with its claims."""
    if panel == "org" and not organization_id:
        raise ValueError("Org panel tokens require organization_id")
    issued_at = to_epoch_seconds(utcnow())
    claims = TokenClaims(
        subject=subject,
        panel=panel,
        token_type=token_type,
        jti=new_id(),
        role=role,
        issued_at=issued_at,
        expires_at=issued_at + int(expires_in.total_seconds()),
        organization_id=organization_id,
    )
    payload: dict[str, Any] = {
        "sub": claims.subject,
        "panel": claims.panel,
        "type": claims.token_type,
        "role": claims.role,
        "jti": claims.jti,
        "iat": claims.issued_at,
        "nbf": claims.issued_at,
        "exp": claims.expires_at,
        "iss": settings.JWT_ISSUER,
        "aud": _audience(panel),
    }
    if organization_id:
        payload["org_id"] = organization_id
    token = jwt.encode(payload, _signing_key(panel, token_type), algorithm=settings.JWT_ALGORITHM)
    return token, claims


def create_org_access_token(*, user_id: str, organization_id: str, role: str) -> tuple[str, TokenClaims]:
    return create_token(
        subject=user_id,
        panel="org",
        token_type="access",
        role=role,
        organization_id=organization_id,
        expires_in=timedelta(minutes=settings.JWT_EXPIRE_MINUTES),
    )


def create_org_refresh_token(*, user_id: str, organization_id: str, role: str) -> tuple[str, TokenClaims]:
    return create_token(
        subject=user_id,
        panel="org",
        token_type="refresh",
        role=role,
        organization_id=organization_id,
        expires_in=timedelta(days=settings.JWT_REFRESH_EXPIRE_DAYS),
    )


def create_platform_access_token(*, platform_user_id: str, role: str) -> tuple[str, TokenClaims]:
    return create_token(
        subject=platform_user_id,
        panel="platform",
        token_type="access",
        role=role,
        expires_in=timedelta(minutes=settings.SUPER_ADMIN_JWT_EXPIRE_MINUTES),
    )


def decode_token(token: str, *, panel: Panel, token_type: TokenType) -> TokenClaims:
    """Verify signature, expiry, issuer, audience and Vocai claims.

    Raises :class:`AuthenticationError` for any failure; the message never says
    *which* check failed beyond "expired" vs "invalid".
    """
    try:
        payload = jwt.decode(
            token,
            _signing_key(panel, token_type),
            algorithms=[settings.JWT_ALGORITHM],
            audience=_audience(panel),
            issuer=settings.JWT_ISSUER,
            options={
                "require_exp": True,
                "require_iat": True,
                "require_sub": True,
                "require_jti": True,
                "require_aud": True,
                "require_iss": True,
                "leeway": JWT_LEEWAY_SECONDS,
            },
        )
    except ExpiredSignatureError as exc:
        raise AuthenticationError("Token has expired", code="TOKEN_EXPIRED") from exc
    except JWTError as exc:
        raise AuthenticationError("Invalid token", code="TOKEN_INVALID") from exc

    if payload.get("panel") != panel or payload.get("type") != token_type:
        raise AuthenticationError("Invalid token", code="TOKEN_INVALID")
    organization_id = payload.get("org_id")
    if panel == "org" and not organization_id:
        raise AuthenticationError("Invalid token", code="TOKEN_INVALID")
    try:
        return TokenClaims(
            subject=str(payload["sub"]),
            panel=panel,
            token_type=token_type,
            jti=str(payload["jti"]),
            role=str(payload.get("role", "")),
            issued_at=int(payload["iat"]),
            expires_at=int(payload["exp"]),
            organization_id=str(organization_id) if organization_id else None,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthenticationError("Invalid token", code="TOKEN_INVALID") from exc


# ─────────────────────────────────────────────────────────────────────────────
# Fernet (AES-128) for secrets we must read back, e.g. agent tool bearer keys
# ─────────────────────────────────────────────────────────────────────────────


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    return Fernet(settings.FERNET_KEY.get_secret_value().encode("utf-8"))


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a value for storage (``agent_tools.auth_value_encrypted``, webhook secrets)."""
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str) -> str:
    """Decrypt a value produced by :func:`encrypt_secret`. Raises ``ValueError`` if tampered."""
    try:
        return _fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Encrypted value is invalid or was encrypted with a different FERNET_KEY") from exc


# ─────────────────────────────────────────────────────────────────────────────
# Hashing / HMAC / random codes
# ─────────────────────────────────────────────────────────────────────────────


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hmac_sha256_hex(secret: SecretStr, message: str) -> str:
    return hmac.new(secret.get_secret_value().encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def constant_time_equals(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def generate_numeric_code(length: int) -> str:
    """Cryptographically random, zero-padded numeric code (e.g. an OTP)."""
    return f"{secrets.randbelow(10**length):0{length}d}"
