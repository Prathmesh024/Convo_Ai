"""
Vocai Celery application & queue configuration (Section 7 & Rule 3/7).

Queues (5 isolated worker pools):
  * ``campaigns``  — outbound campaign pacing & per-contact dialing
  * ``embeddings`` — document text extraction, chunking & OpenAI 384d embeddings
  * ``ai``         — post-call Gemini summary, sentiment, disposition & S3 recording upload
  * ``billing``    — hourly Redis -> PostgreSQL usage_records rollup
  * ``webhooks``   — HMAC-SHA256 signed customer webhook delivery & exponential retries
"""

# Rule 3: app.config must be imported first so provider SDK keys are exported
# to os.environ before any worker module imports an SDK client.
from app.config import settings  # isort: skip

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
import functools
import logging
from typing import Any, ParamSpec, TypeVar

from redis.asyncio import Redis

logger = logging.getLogger(__name__)

P = ParamSpec("P")
R = TypeVar("R")

QUEUE_NAMES: tuple[str, ...] = ("campaigns", "embeddings", "ai", "billing", "webhooks")

CELERY_TASK_ROUTES: dict[str, dict[str, str]] = {
    "app.tasks.campaign_tasks.*": {"queue": "campaigns"},
    "tasks.campaign_tasks.*": {"queue": "campaigns"},
    "app.tasks.embedding_tasks.*": {"queue": "embeddings"},
    "tasks.embedding_tasks.*": {"queue": "embeddings"},
    "app.tasks.post_call_tasks.dispatch_call_webhooks": {"queue": "webhooks"},
    "app.tasks.post_call_tasks.deliver_webhook_task": {"queue": "webhooks"},
    "app.tasks.post_call_tasks.retry_pending_webhooks": {"queue": "webhooks"},
    "tasks.webhook_tasks.*": {"queue": "webhooks"},
    "app.tasks.post_call_tasks.*": {"queue": "ai"},
    "tasks.post_call_tasks.*": {"queue": "ai"},
    "app.tasks.billing_tasks.*": {"queue": "billing"},
    "tasks.billing_tasks.*": {"queue": "billing"},
}

CELERY_BEAT_SCHEDULE: dict[str, dict[str, Any]] = {
    "tick-active-campaigns-every-5s": {
        "task": "app.tasks.campaign_tasks.tick_active_campaigns",
        "schedule": 5.0,
        "options": {"queue": "campaigns"},
    },
    "retry-pending-webhooks-every-30s": {
        "task": "app.tasks.post_call_tasks.retry_pending_webhooks",
        "schedule": 30.0,
        "options": {"queue": "webhooks"},
    },
    "sync-usage-records-hourly": {
        "task": "app.tasks.billing_tasks.sync_usage_records",
        "schedule": 3600.0,
        "options": {"queue": "billing"},
    },
    "reconcile-quota-every-5min": {
        "task": "app.tasks.billing_tasks.reconcile_quota",
        "schedule": 300.0,
        "options": {"queue": "billing"},
    },
    "reconcile-expired-leases-every-2min": {
        "task": "app.tasks.billing_tasks.reconcile_expired_leases_all",
        "schedule": 120.0,
        "options": {"queue": "billing"},
    },
    "expire-minute-grants-hourly": {
        "task": "app.tasks.billing_tasks.expire_minute_grants",
        "schedule": 3600.0,
        "options": {"queue": "billing"},
    },
    "sync-billing-cycle-limits-daily": {
        "task": "app.tasks.billing_tasks.sync_billing_cycle_limits",
        "schedule": 86400.0,
        "options": {"queue": "billing"},
    },
    "reconcile-minute-pack-payments-every-15min": {
        "task": "app.tasks.billing_tasks.reconcile_minute_pack_payments",
        "schedule": 900.0,
        "options": {"queue": "billing"},
    },
}

TASK_MODULES: list[str] = [
    "app.tasks.campaign_tasks",
    "app.tasks.embedding_tasks",
    "app.tasks.post_call_tasks",
    "app.tasks.billing_tasks",
]


def run_async(coro: Coroutine[Any, Any, R]) -> R:
    """Rule 7: Run an async coroutine inside a fresh event loop per Celery task."""
    return asyncio.run(coro)


@asynccontextmanager
async def task_redis() -> AsyncIterator[Redis]:
    """Per-task Redis client bound to the current ``asyncio.run()`` event loop."""
    client = Redis.from_url(
        settings.REDIS_URL,
        socket_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_connect_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
        decode_responses=True,
    )
    try:
        yield client
    finally:
        await client.aclose()


class _AsyncResultStub:
    """Lightweight result stub returned by ``.delay()`` / ``.apply_async()`` when Celery is not installed."""

    def __init__(self, task_name: str, args: tuple[Any, ...], kwargs: dict[str, Any], countdown: float | None = None) -> None:
        self.id = f"local-{task_name}"
        self.task_name = task_name
        self.args = args
        self.kwargs = kwargs
        self.countdown = countdown


class _FallbackConf(dict[str, Any]):
    """Dict-like Celery configuration object supporting attribute access."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


class _FallbackCelery:
    """Drop-in stand-in when ``celery`` is not installed in a lightweight dev/test venv."""

    def __init__(self, main: str, *, broker: str, backend: str, include: list[str]) -> None:
        self.main = main
        self.tasks: dict[str, Any] = {}
        self.conf = _FallbackConf(
            broker_url=broker,
            result_backend=backend,
            include=list(include),
            task_serializer="json",
            result_serializer="json",
            accept_content=["json"],
            timezone="UTC",
            enable_utc=True,
            task_acks_late=True,
            worker_prefetch_multiplier=1,
            task_track_started=True,
            result_expires=3600,
            task_default_queue="campaigns",
            task_queues=list(QUEUE_NAMES),
            task_routes=dict(CELERY_TASK_ROUTES),
            beat_schedule=dict(CELERY_BEAT_SCHEDULE),
        )

    def task(
        self,
        *dargs: Any,
        name: str | None = None,
        queue: str | None = None,
        bind: bool = False,
        max_retries: int = 3,
        default_retry_delay: int = 10,
        **dkwargs: Any,
    ) -> Callable[[Callable[P, R]], Any]:
        def decorator(func: Callable[P, R]) -> Any:
            task_name = name or f"{func.__module__}.{func.__qualname__}"

            @functools.wraps(func)
            def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                if bind:
                    return func(wrapper, *args, **kwargs)  # type: ignore[arg-type]
                return func(*args, **kwargs)

            def delay(*args: Any, **kwargs: Any) -> _AsyncResultStub:
                logger.debug("Queuing task %s (queue=%s) args=%s kwargs=%s", task_name, queue, args, kwargs)
                return _AsyncResultStub(task_name, args, kwargs)

            def apply_async(
                args: tuple[Any, ...] | list[Any] | None = None,
                kwargs: dict[str, Any] | None = None,
                *,
                countdown: float | None = None,
                eta: Any = None,
                queue: str | None = queue,
                **options: Any,
            ) -> _AsyncResultStub:
                resolved_args = tuple(args or ())
                resolved_kwargs = dict(kwargs or {})
                logger.debug(
                    "Scheduling task %s (queue=%s, countdown=%s) args=%s",
                    task_name,
                    queue,
                    countdown,
                    resolved_args,
                )
                return _AsyncResultStub(task_name, resolved_args, resolved_kwargs, countdown=countdown)

            def retry(exc: Exception | None = None, countdown: float | None = None, **_: Any) -> None:
                if exc is not None:
                    raise exc
                raise RuntimeError(f"Task {task_name} requested retry")

            wrapper.name = task_name  # type: ignore[attr-defined]
            wrapper.queue = queue  # type: ignore[attr-defined]
            wrapper.max_retries = max_retries  # type: ignore[attr-defined]
            wrapper.default_retry_delay = default_retry_delay  # type: ignore[attr-defined]
            wrapper.delay = delay  # type: ignore[attr-defined]
            wrapper.apply_async = apply_async  # type: ignore[attr-defined]
            wrapper.retry = retry  # type: ignore[attr-defined]
            wrapper.run = func  # type: ignore[attr-defined]
            self.tasks[task_name] = wrapper
            return wrapper

        if dargs and callable(dargs[0]):
            return decorator(dargs[0])
        return decorator


def _create_celery_app() -> Any:
    try:
        from celery import Celery  # type: ignore[import-not-found]
        from kombu import Queue  # type: ignore[import-not-found]

        app = Celery(
            "vocai",
            broker=settings.celery_broker_url,
            backend=settings.celery_result_backend,
            include=TASK_MODULES,
        )
        app.conf.update(
            task_serializer="json",
            result_serializer="json",
            accept_content=["json"],
            timezone="UTC",
            enable_utc=True,
            task_acks_late=True,
            worker_prefetch_multiplier=1,
            task_track_started=True,
            result_expires=3600,
            task_default_queue="campaigns",
            task_queues=tuple(Queue(q) for q in QUEUE_NAMES),
            task_routes=CELERY_TASK_ROUTES,
            beat_schedule=CELERY_BEAT_SCHEDULE,
        )
        return app
    except ImportError:
        return _FallbackCelery(
            "vocai",
            broker=settings.celery_broker_url,
            backend=settings.celery_result_backend,
            include=TASK_MODULES,
        )


celery_app = _create_celery_app()

__all__ = [
    "CELERY_BEAT_SCHEDULE",
    "CELERY_TASK_ROUTES",
    "QUEUE_NAMES",
    "TASK_MODULES",
    "celery_app",
    "run_async",
    "task_redis",
]
