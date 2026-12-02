"""
Vocai FastAPI application.

Run locally:  uvicorn app.main:app --reload --port 8000        (from backend/)
Production:   uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 4 --proxy-headers
"""

# app.config must be imported first: it validates settings and exports provider
# keys into os.environ before any SDK client can be constructed (Rule 3).
from app.config import settings  # isort: skip

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import __version__
from app.ai.registry import ai_registry
from app.api.health import router as health_router
from app.api.platform import platform_router
from app.api.v1 import api_router
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging
from app.database import check_database, dispose_engine
from app.middleware.audit_middleware import AuditLogMiddleware
from app.middleware.request_id import RequestIdMiddleware
from app.redis_client import check_redis, close_redis
from app.services.email_service import email_service
from app.telephony import telephony_router
from app.api.razorpay_webhook import router as razorpay_webhook_router
from app.voice.ws_router import voice_ws_router

logger = logging.getLogger("app.main")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    logger.info("Starting %s %s (env=%s)", settings.APP_NAME, __version__, settings.APP_ENV)
    await email_service.startup()
    await ai_registry.startup()
    database_ok, redis_ok = await asyncio.gather(check_database(), check_redis())
    if not (database_ok and redis_ok):
        logger.error("Dependencies not ready: postgres=%s redis=%s (see /health/ready)", database_ok, redis_ok)
    try:
        yield
    finally:
        logger.info("Shutting down")
        await ai_registry.shutdown()
        await email_service.shutdown()
        await close_redis()
        await dispose_engine()


def create_app() -> FastAPI:
    show_docs = not settings.is_production
    app = FastAPI(
        title=f"{settings.APP_NAME} API",
        version=__version__,
        description="Multi-tenant AI Voice Agent platform — Codiastic Soft Pvt. Ltd.",
        lifespan=lifespan,
        docs_url="/docs" if show_docs else None,
        redoc_url="/redoc" if show_docs else None,
        openapi_url="/openapi.json" if show_docs else None,
    )
    register_exception_handlers(app)

    # Starlette runs the LAST-added middleware first: RequestId → CORS → Audit → routes.
    app.add_middleware(AuditLogMiddleware, path_prefix=settings.API_V1_PREFIX)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["X-Request-ID", "Retry-After"],
    )
    app.add_middleware(RequestIdMiddleware)

    app.include_router(health_router)
    app.include_router(api_router, prefix=settings.API_V1_PREFIX)
    app.include_router(platform_router, prefix=settings.PLATFORM_API_PREFIX)
    app.include_router(telephony_router)
    app.include_router(razorpay_webhook_router)
    app.include_router(voice_ws_router)
    return app


app = create_app()
