"""
Sliding-window rate limiter in Redis (Section 10.6).

One sorted set per key; each request adds a member scored by Redis server time
(``TIME`` inside Lua, so API workers with drifting clocks agree). The script
evicts entries older than the window, counts, and admits atomically.

Fails OPEN on Redis errors: a Redis blip should degrade protection, not take
the API down. (OTP issuance has its own Redis-backed limits that fail closed.)
"""

import logging
from dataclasses import dataclass
from typing import Final

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.ids import new_id

logger = logging.getLogger(__name__)

_SLIDING_WINDOW_LUA: Final[str] = """
local key = KEYS[1]
local window_ms = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, 0, now_ms - window_ms)
local count = redis.call('ZCARD', key)
if count < limit then
    redis.call('ZADD', key, now_ms, ARGV[3])
    redis.call('PEXPIRE', key, window_ms)
    return {1, limit - count - 1, 0}
end
local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local retry_ms = window_ms
if oldest[2] then retry_ms = tonumber(oldest[2]) + window_ms - now_ms end
return {0, 0, retry_ms}
"""


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int


class SlidingWindowRateLimiter:
    def __init__(self, redis: Redis) -> None:
        self._script = redis.register_script(_SLIDING_WINDOW_LUA)

    async def hit(self, key: str, *, limit: int, window_seconds: int) -> RateLimitResult:
        try:
            allowed, remaining, retry_ms = await self._script(keys=[key], args=[window_seconds * 1000, limit, new_id()])
        except RedisError:
            logger.warning("Rate limiter unavailable (Redis error); allowing request", extra={"key": key})
            return RateLimitResult(allowed=True, limit=limit, remaining=limit, retry_after_seconds=0)
        return RateLimitResult(
            allowed=bool(int(allowed)),
            limit=limit,
            remaining=int(remaining),
            retry_after_seconds=max(1, -(-int(retry_ms) // 1000)) if not int(allowed) else 0,
        )
