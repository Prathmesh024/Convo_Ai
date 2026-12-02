"""Liveness and readiness probes (for Nginx/PM2/uptime monitors)."""

import asyncio

from fastapi import APIRouter, status
from fastapi.responses import JSONResponse

from app import __version__
from app.config import settings
from app.database import check_database
from app.redis_client import check_redis

router = APIRouter(tags=["Health"])


@router.get("/health", summary="Liveness: the process is up")
async def liveness() -> dict[str, str]:
    return {"status": "ok", "service": settings.APP_NAME, "version": __version__}


@router.get("/health/ready", summary="Readiness: PostgreSQL and Redis are reachable")
async def readiness() -> JSONResponse:
    database_ok, redis_ok = await asyncio.gather(check_database(), check_redis())
    ready = database_ok and redis_ok
    return JSONResponse(
        status_code=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "status": "ready" if ready else "degraded",
            "checks": {"postgres": "ok" if database_ok else "fail", "redis": "ok" if redis_ok else "fail"},
        },
    )

