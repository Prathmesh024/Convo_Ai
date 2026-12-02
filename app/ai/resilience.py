"""
Resilience helpers shared by every provider integration (LLM, STT, TTS, telephony).

* :class:`CircuitBreaker` — Redis-backed, so all uvicorn workers and Celery
  processes share one view of a failing provider. After
  ``failure_threshold`` failures inside ``window_seconds`` the circuit opens for
  ``recovery_seconds``; while open, callers skip the provider instantly instead
  of waiting on timeouts. If Redis itself is unreachable the breaker fails
  OPEN-to-traffic (reports closed) so a Redis blip cannot take AI offline.
* :func:`retry_with_backoff` — exponential backoff with full jitter for
  retryable errors (429/503/timeouts), honouring ``Retry-After`` when given.
"""

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Final, TypeVar

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.ai.errors import AIProviderError, ProviderRateLimitError
from app.redis_client import global_key

logger = logging.getLogger(__name__)

T = TypeVar("T")

MAX_RETRY_AFTER_SECONDS: Final[float] = 5.0  # Never stall a live call longer than this on one retry.

_RECORD_FAILURE_LUA: Final[str] = """
local failures = redis.call('INCR', KEYS[1])
if failures == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
if failures >= tonumber(ARGV[2]) then
    redis.call('SET', KEYS[2], '1', 'EX', ARGV[3])
    redis.call('DEL', KEYS[1])
    return 1
end
return 0
"""


class CircuitBreaker:
    _redis_down_until: float = 0.0

    def __init__(
        self,
        redis: Redis,
        name: str,
        *,
        failure_threshold: int,
        recovery_seconds: int,
        window_seconds: int = 60,
    ) -> None:
        self.name = name
        self._redis = redis
        self._failure_threshold = failure_threshold
        self._recovery_seconds = recovery_seconds
        self._window_seconds = window_seconds
        self._failures_key = global_key("circuit", name, "failures")
        self._open_key = global_key("circuit", name, "open")

    async def is_open(self) -> bool:
        if time.monotonic() < CircuitBreaker._redis_down_until:
            return False
        try:
            return bool(await self._redis.exists(self._open_key))
        except RedisError:
            CircuitBreaker._redis_down_until = time.monotonic() + 30.0
            logger.warning("Circuit breaker %s: Redis unavailable, treating as closed (suppressing checks for 30s)", self.name)
            return False

    async def record_success(self) -> None:
        if time.monotonic() < CircuitBreaker._redis_down_until:
            return
        try:
            await self._redis.delete(self._failures_key)
        except RedisError:
            CircuitBreaker._redis_down_until = time.monotonic() + 30.0
            logger.warning("Circuit breaker %s: could not record success", self.name)

    async def record_failure(self) -> bool:
        """Record one failure; returns True if this failure opened the circuit."""
        try:
            opened = await self._redis.eval(
                _RECORD_FAILURE_LUA,
                2,
                self._failures_key,
                self._open_key,
                self._window_seconds,
                self._failure_threshold,
                self._recovery_seconds,
            )
        except RedisError:
            logger.warning("Circuit breaker %s: could not record failure", self.name)
            return False
        if opened:
            logger.error("Circuit breaker OPEN for %s (%ss)", self.name, self._recovery_seconds)
        return bool(opened)

    async def reset(self) -> None:
        try:
            await self._redis.delete(self._failures_key, self._open_key)
        except RedisError:
            logger.warning("Circuit breaker %s: could not reset", self.name)

    async def snapshot(self) -> dict[str, object]:
        try:
            open_ttl, failures = await asyncio.gather(
                self._redis.ttl(self._open_key), self._redis.get(self._failures_key)
            )
        except RedisError:
            return {"name": self.name, "state": "unknown"}
        is_open = open_ttl is not None and open_ttl > 0
        return {
            "name": self.name,
            "state": "open" if is_open else "closed",
            "reopens_in_seconds": open_ttl if is_open else 0,
            "recent_failures": int(failures or 0),
        }


async def retry_with_backoff(
    operation: Callable[[], Awaitable[T]],
    *,
    max_attempts: int,
    base_delay_seconds: float,
    max_delay_seconds: float = 8.0,
) -> T:
    """Run ``operation``; retry only :class:`AIProviderError` subclasses marked retryable.

    ``max_attempts`` counts retries AFTER the first try (0 = no retry).
    """
    attempt = 0
    while True:
        try:
            return await operation()
        except AIProviderError as exc:
            if not exc.retryable or attempt >= max_attempts:
                raise
            delay = random.uniform(0, min(max_delay_seconds, base_delay_seconds * (2**attempt)))  # noqa: S311 - jitter, not crypto
            if isinstance(exc, ProviderRateLimitError) and exc.retry_after_seconds:
                delay = min(max(delay, exc.retry_after_seconds), MAX_RETRY_AFTER_SECONDS)
            attempt += 1
            logger.info("Retrying %s/%s in %.2fs after: %s", exc.provider, exc.model, delay, exc)
            await asyncio.sleep(delay)
