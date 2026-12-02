"""Celery application configuration for Vocai.

Uses Redis as broker and result backend.
Worker tasks execute heavy / long-running operations out-of-band:
- Document parsing, text chunking, and local embedding generation (RAG)
- Webhook delivery retries with exponential backoff
"""

import logging
from celery import Celery

from app.config import settings

logger = logging.getLogger(__name__)

celery_app = Celery(
    "vocai",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=["app.tasks.embedding_tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone=settings.DEFAULT_TIMEZONE,
    enable_utc=True,
    task_track_started=True,
    task_time_limit=300,  # Hard timeout: 5 minutes
    task_soft_time_limit=240,  # Soft timeout: 4 minutes
    worker_prefetch_multiplier=1,  # Prevent worker from hoarding heavy embedding tasks
)
