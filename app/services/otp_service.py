"""
Email one-time passwords stored in Redis.

Redis layout (email is hashed so no PII appears in key names)::

    vocai:otp:<purpose>:<email_hash>            HASH {digest, attempts}   TTL = OTP_TTL_SECONDS
    vocai:otp:cooldown:<purpose>:<email_hash>   "1"                       TTL = OTP_RESEND_COOLDOWN_SECONDS
    vocai:otp:sends:<email_hash>                counter                   TTL = 1 hour
    vocai:otp:lock:<purpose>:<email_hash>       "1"                       TTL = OTP_LOCKOUT_SECONDS

Guarantees
* The code itself is never stored: only HMAC-SHA256(OTP_HMAC_SECRET, purpose:email:code).
* Issuing a new code invalidates the previous one (the hash is overwritten).
* Verification is one atomic Lua script: compare, count the attempt, consume
  on success, lock the address after OTP_MAX_VERIFY_ATTEMPTS failures. Two
  concurrent requests can never both succeed with the same code.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from redis.asyncio import Redis

from app.config import settings
from app.core.exceptions import AppError, RateLimitedError
from app.core.security import generate_numeric_code, hmac_sha256_hex, sha256_hex
from app.redis_client import global_key


class OtpPurpose(StrEnum):
    LOGIN = "login"
    REGISTER = "register"


PURPOSE_LABELS: Final[dict[OtpPurpose, str]] = {
    OtpPurpose.LOGIN: "sign-in",
    OtpPurpose.REGISTER: "verification",
}

_VERIFY_LUA: Final[str] = """
if redis.call('EXISTS', KEYS[2]) == 1 then
    return {-2, redis.call('TTL', KEYS[2])}
end
local stored = redis.call('HGET', KEYS[1], 'digest')
if not stored then
    return {-1, 0}
end
if stored == ARGV[1] then
    redis.call('DEL', KEYS[1])
    return {1, 0}
end
local attempts = redis.call('HINCRBY', KEYS[1], 'attempts', 1)
local max_attempts = tonumber(ARGV[2])
if attempts >= max_attempts then
    redis.call('DEL', KEYS[1])
    redis.call('SET', KEYS[2], '1', 'EX', ARGV[3])
    return {-3, tonumber(ARGV[3])}
end
return {0, max_attempts - attempts}
"""


@dataclass(frozen=True, slots=True)
class OtpIssueResult:
    expires_in_seconds: int
    resend_after_seconds: int


def normalize_email(email: str) -> str:
    return email.strip().lower()


class OtpService:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._verify_script = redis.register_script(_VERIFY_LUA)

    @staticmethod
    def _email_id(email: str) -> str:
        return sha256_hex(normalize_email(email))[:32]

    def _keys(self, email: str, purpose: OtpPurpose) -> tuple[str, str, str, str]:
        email_id = self._email_id(email)
        return (
            global_key("otp", purpose.value, email_id),
            global_key("otp", "cooldown", purpose.value, email_id),
            global_key("otp", "sends", email_id),
            global_key("otp", "lock", purpose.value, email_id),
        )

    @staticmethod
    def _digest(email: str, purpose: OtpPurpose, code: str) -> str:
        return hmac_sha256_hex(settings.OTP_HMAC_SECRET, f"{purpose.value}:{normalize_email(email)}:{code}")

    async def issue(self, email: str, purpose: OtpPurpose) -> tuple[str, OtpIssueResult]:
        """Generate and store a new code. Enforces lockout, resend cooldown and hourly cap."""
        otp_key, cooldown_key, sends_key, lock_key = self._keys(email, purpose)

        lock_ttl = await self._redis.ttl(lock_key)
        if lock_ttl and lock_ttl > 0:
            raise RateLimitedError(
                "Too many incorrect codes. Try again later.", code="OTP_LOCKED", retry_after_seconds=lock_ttl
            )

        acquired = await self._redis.set(cooldown_key, "1", nx=True, ex=settings.OTP_RESEND_COOLDOWN_SECONDS)
        if not acquired:
            wait = await self._redis.ttl(cooldown_key)
            raise RateLimitedError(
                "Please wait before requesting another code.",
                code="OTP_COOLDOWN",
                retry_after_seconds=wait if wait and wait > 0 else settings.OTP_RESEND_COOLDOWN_SECONDS,
            )

        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incr(sends_key)
            pipe.expire(sends_key, 3600, nx=True)
            sends, _ = await pipe.execute()
        if int(sends) > settings.OTP_MAX_SENDS_PER_HOUR:
            wait = await self._redis.ttl(sends_key)
            raise RateLimitedError(
                "Too many codes requested for this email. Try again later.",
                code="OTP_SEND_LIMIT",
                retry_after_seconds=wait if wait and wait > 0 else 3600,
            )

        code = generate_numeric_code(settings.OTP_LENGTH)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.delete(otp_key)
            pipe.hset(otp_key, mapping={"digest": self._digest(email, purpose, code), "attempts": 0})
            pipe.expire(otp_key, settings.OTP_TTL_SECONDS)
            await pipe.execute()
        return code, OtpIssueResult(
            expires_in_seconds=settings.OTP_TTL_SECONDS,
            resend_after_seconds=settings.OTP_RESEND_COOLDOWN_SECONDS,
        )

    async def discard_code(self, email: str, purpose: OtpPurpose) -> None:
        """Drop the code but keep the cooldown (used when no account exists)."""
        otp_key, _, _, _ = self._keys(email, purpose)
        await self._redis.delete(otp_key)

    async def revoke(self, email: str, purpose: OtpPurpose) -> None:
        """Drop the code AND the cooldown (used when email delivery failed)."""
        otp_key, cooldown_key, _, _ = self._keys(email, purpose)
        await self._redis.delete(otp_key, cooldown_key)

    async def verify(self, email: str, purpose: OtpPurpose, code: str) -> None:
        """Consume a valid code or raise. Never reveals whether the email exists."""
        otp_key, _, _, lock_key = self._keys(email, purpose)
        status, value = await self._verify_script(
            keys=[otp_key, lock_key],
            args=[
                self._digest(email, purpose, code.strip()),
                settings.OTP_MAX_VERIFY_ATTEMPTS,
                settings.OTP_LOCKOUT_SECONDS,
            ],
        )
        status, value = int(status), int(value)
        if status == 1:
            return
        if status == 0:
            raise AppError(
                "The code is incorrect.",
                code="OTP_INVALID",
                details={"remaining_attempts": value},
            )
        if status == -1:
            raise AppError("The code has expired or is invalid. Request a new one.", code="OTP_EXPIRED")
        raise RateLimitedError(
            "Too many incorrect codes. Try again later.", code="OTP_LOCKED", retry_after_seconds=value
        )
