"""
Vocai background Celery tasks package.

Modules:
  * ``campaign_tasks``  — Outbound campaign pacing & contact dialing (queue: ``campaigns``)
  * ``embedding_tasks`` — Document chunking & OpenAI 384d embeddings (queue: ``embeddings``)
  * ``post_call_tasks`` — Gemini call analysis, S3 recording upload & webhooks (queues: ``ai``, ``webhooks``)
  * ``billing_tasks``   — Hourly usage_records synchronization (queue: ``billing``)
"""

from app.tasks.billing_tasks import sync_usage_records
from app.tasks.campaign_tasks import (
    dial_contact,
    is_within_calling_window,
    pace_campaign,
    tick_active_campaigns,
)
from app.tasks.embedding_tasks import generate_embeddings, process_document
from app.tasks.post_call_tasks import (
    analyze_call,
    deliver_webhook_task,
    dispatch_call_webhooks,
    generate_summary,
    retry_pending_webhooks,
    sign_webhook_payload,
    upload_recording_to_s3,
    webhook_dispatch,
)

__all__ = [
    "analyze_call",
    "deliver_webhook_task",
    "dial_contact",
    "dispatch_call_webhooks",
    "generate_embeddings",
    "generate_summary",
    "is_within_calling_window",
    "pace_campaign",
    "process_document",
    "retry_pending_webhooks",
    "sign_webhook_payload",
    "sync_usage_records",
    "tick_active_campaigns",
    "upload_recording_to_s3",
    "webhook_dispatch",
]
