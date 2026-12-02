"""
Shared async Redis client (redis-py 5, asyncio).

Key hygiene
-----------
Every key goes through one of the builders below so the whole keyspace is
namespaced by ``REDIS_KEY_PREFIX``:

* :func:`org_key` — tenant data. Always scoped by ``organization_id``
  (multi-tenant isolation rule), e.g. ``vocai:org:<org_id>:refresh:<user>:<jti>``.
* :func:`global_key` — data that exists before a tenant is known (OTP login,
  per-IP rate limits) or is platform-wide (provider concurrency counters).

Never build keys with ad-hoc f-strings elsewhere in the codebase.
"""

import logging

from redis.asyncio import ConnectionPool, Redis
from redis.exceptions import RedisError

from app.config import settings

logger = logging.getLogger(__name__)

redis_pool: ConnectionPool = ConnectionPool.from_url(
    settings.REDIS_URL,
    max_connections=settings.REDIS_MAX_CONNECTIONS,
    socket_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
    socket_connect_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
    health_check_interval=30,
    retry_on_timeout=True,
    decode_responses=True,
)

redis: Redis = Redis(connection_pool=redis_pool)


def _clean(part: str | int) -> str:
    value = str(part)
    if not value or ":" in value or any(char.isspace() for char in value):
        raise ValueError(f"Invalid Redis key segment: {value!r}")
    return value


def org_key(organization_id: str, *parts: str | int) -> str:
    """Tenant-scoped key: ``<prefix>:org:<organization_id>:<parts...>``."""
    return ":".join([settings.REDIS_KEY_PREFIX, "org", _clean(organization_id), *map(_clean, parts)])


def global_key(*parts: str | int) -> str:
    """Non-tenant key: ``<prefix>:<parts...>``."""
    if not parts:
        raise ValueError("global_key requires at least one segment")
    return ":".join([settings.REDIS_KEY_PREFIX, *map(_clean, parts)])


def get_redis() -> Redis:
    """FastAPI dependency returning the shared client (overridable in tests)."""
    return redis


async def check_redis() -> bool:
    """Readiness probe."""
    try:
        return bool(await redis.ping())
    except RedisError:
        logger.exception("Redis readiness check failed")
        return False


async def close_redis() -> None:
    await redis.aclose()
    await redis_pool.disconnect()
