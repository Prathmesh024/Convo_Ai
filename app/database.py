"""
Async SQLAlchemy engine and sessions (PostgreSQL 15 + pgvector via asyncpg).

* One pooled engine per process for the API (``engine`` / ``get_db``).
* ``task_session()`` for Celery tasks: Rule 7 runs each task inside
  ``asyncio.run()``, i.e. a fresh event loop per task. Pooled asyncpg
  connections are bound to the loop that created them, so tasks use a
  ``NullPool`` engine that opens and closes its own connection.
* Section 11 / Rule 6: the pgvector codec is registered on every new asyncpg
  connection. Embeddings must therefore be passed as Python lists / numpy
  arrays, not as ``'[0.1, ...]'`` strings.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from pgvector.asyncpg import register_vector
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import settings

logger = logging.getLogger(__name__)


def _connect_args(application_name: str) -> dict[str, Any]:
    server_settings = {
        "application_name": application_name,
        # Naive timestamps are UTC (Rule 1); make NOW() agree with the app.
        "timezone": "UTC",
    }
    if settings.DB_STATEMENT_TIMEOUT_MS:
        server_settings["statement_timeout"] = str(settings.DB_STATEMENT_TIMEOUT_MS)
    return {"server_settings": server_settings}


async def _register_pgvector(connection: Any) -> None:
    try:
        await register_vector(connection)
    except ValueError:
        # The `vector` type does not exist until the first migration has run
        # (CREATE EXTENSION vector). Don't break connections before that.
        logger.warning("pgvector type not found - run `alembic upgrade head` to create the extension")


def _attach_pgvector(target_engine: AsyncEngine) -> None:
    @event.listens_for(target_engine.sync_engine, "connect")
    def _on_connect(dbapi_connection: Any, _connection_record: Any) -> None:
        dbapi_connection.run_async(_register_pgvector)


def _build_engine(*, application_name: str, use_null_pool: bool) -> AsyncEngine:
    pool_kwargs: dict[str, Any]
    if use_null_pool:
        pool_kwargs = {"poolclass": NullPool}
    else:
        pool_kwargs = {
            "pool_size": settings.DB_POOL_SIZE,
            "max_overflow": settings.DB_MAX_OVERFLOW,
            "pool_timeout": settings.DB_POOL_TIMEOUT_SECONDS,
            "pool_recycle": settings.DB_POOL_RECYCLE_SECONDS,
            "pool_pre_ping": True,
        }
    new_engine = create_async_engine(
        settings.DATABASE_URL,
        echo=settings.DB_ECHO,
        connect_args=_connect_args(application_name),
        **pool_kwargs,
    )
    _attach_pgvector(new_engine)
    return new_engine


engine: AsyncEngine = _build_engine(application_name="vocai-api", use_null_pool=False)

AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,  # Objects stay usable after commit (no implicit refresh I/O).
    autoflush=False,
)


async def get_db() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request. Services commit explicitly;
    anything left uncommitted is rolled back when the request ends."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


@asynccontextmanager
async def task_session() -> AsyncIterator[AsyncSession]:
    """Session for Celery tasks running under ``asyncio.run()`` (Rule 7)."""
    task_engine = _build_engine(application_name="vocai-worker", use_null_pool=True)
    session_factory = async_sessionmaker(bind=task_engine, expire_on_commit=False, autoflush=False)
    try:
        async with session_factory() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise
    finally:
        await task_engine.dispose()


async def check_database() -> bool:
    """Readiness probe: can we run a trivial query?"""
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        return True
    except Exception:  # noqa: BLE001 - any failure means "not ready"
        logger.exception("Database readiness check failed")
        return False


async def dispose_engine() -> None:
    await engine.dispose()
