"""
Post-call Celery tasks (Section 7, 10.8):
  * ``analyze_call``            — Gemini/LLM post-call summary, sentiment, disposition & entity extraction
  * ``upload_recording_to_s3``  — Mirrors provider call recording to AWS S3
  * ``dispatch_call_webhooks``  — Creates & dispatches customer webhook deliveries
  * ``deliver_webhook_task``    — HMAC-SHA256 signed webhook POST with 1s->5s->30s->5m->30m backoff
  * ``retry_pending_webhooks``  — Periodic scanner for due webhook retries
"""

from __future__ import annotations

from datetime import timedelta
import hashlib
import hmac
import json
import logging
import re
from typing import Any

import httpx
from redis.asyncio import Redis
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ai.llm_router import LLMRouter
from app.ai.registry import task_ai_registry
from app.ai.types import ChatMessage
from app.celery_app import celery_app, run_async, task_redis
from app.config import WEBHOOK_RETRY_DELAYS_SECONDS, settings
from app.core.ids import new_id
from app.core.security import decrypt_secret
from app.core.time import utcnow
from app.database import task_session
from app.models import (
    Call,
    CallAnalysis,
    WebhookDelivery,
    WebhookEndpoint,
)
from app.models.enums import CallStatus, Sentiment, WebhookDeliveryStatus
from app.redis_client import org_key

logger = logging.getLogger(__name__)

_ANALYSIS_SYSTEM_PROMPT = """You are an expert post-call conversation analyst for Vocai AI Voice Agents.
Analyze the phone call transcript and return ONLY a valid JSON object with the following keys:
- "summary": A concise 1-3 sentence summary of what happened on the call.
- "sentiment": Exactly one of "POSITIVE", "NEUTRAL", or "NEGATIVE".
- "disposition": A short uppercase outcome code such as "PAYMENT_AGREED", "CALLBACK_REQUESTED", "INTERESTED", "NOT_INTERESTED", "DISPUTED", "HUMAN_ESCALATION", "VOICEMAIL", or "COMPLETED".
- "extracted_data": A JSON object containing any key facts mentioned (e.g., promised_amount, callback_date, customer_issue).
- "next_action": A short recommended follow-up action for the business team.
"""


def sign_webhook_payload(payload_bytes: bytes, secret: str) -> str:
    """Compute ``sha256=<hex>`` HMAC-SHA256 signature for customer webhook deliveries (Section 10.8)."""
    digest = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _format_transcript_for_llm(call: Call) -> str:
    if call.transcript is None:
        return ""
    if call.transcript.raw_transcript and call.transcript.raw_transcript.strip():
        return call.transcript.raw_transcript.strip()
    if call.transcript.turns:
        lines: list[str] = []
        for turn in call.transcript.turns:
            if isinstance(turn, dict):
                speaker = str(turn.get("speaker") or "speaker").upper()
                text = str(turn.get("text") or "").strip()
                if text:
                    lines.append(f"{speaker}: {text}")
        return "\n".join(lines)
    return ""


def _parse_json_object(raw_text: str | None) -> dict[str, Any]:
    if not raw_text:
        return {}
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                return parsed if isinstance(parsed, dict) else {}
            except ValueError:
                pass
    return {}


def _normalize_sentiment(raw_sentiment: Any) -> Sentiment:
    val = str(raw_sentiment or "NEUTRAL").strip().upper()
    if val in ("POSITIVE", "POS"):
        return Sentiment.POSITIVE
    if val in ("NEGATIVE", "NEG"):
        return Sentiment.NEGATIVE
    return Sentiment.NEUTRAL


def _fallback_heuristic_analysis(call: Call, transcript_text: str) -> dict[str, Any]:
    """Deterministic fallback when transcript is empty or no LLM key is configured in local dev/test."""
    if not transcript_text:
        disposition = call.status.value if call.status != CallStatus.COMPLETED else "NO_CONVERSATION"
        return {
            "summary": f"Call ended with status {call.status.value} (duration: {call.duration_sec or 0}s).",
            "sentiment": Sentiment.NEUTRAL,
            "disposition": disposition,
            "extracted_data": {"duration_sec": call.duration_sec or 0},
            "next_action": "Retry call if customer was unreachable.",
            "model_used": "heuristic-fallback",
        }

    lower_txt = transcript_text.lower()
    if any(w in lower_txt for w in ("pay", "agreed", "thank", "sure", "interested", "yes")):
        sentiment = Sentiment.POSITIVE
        disposition = "PAYMENT_AGREED" if "pay" in lower_txt else "INTERESTED"
    elif any(w in lower_txt for w in ("angry", "dispute", "stop", "never", "complain", "not interested")):
        sentiment = Sentiment.NEGATIVE
        disposition = "DISPUTED" if "dispute" in lower_txt else "NOT_INTERESTED"
    else:
        sentiment = Sentiment.NEUTRAL
        disposition = "COMPLETED"

    snippet = transcript_text[:240].replace("\n", " ")
    return {
        "summary": f"Call completed ({call.duration_sec or 0}s). Transcript excerpt: {snippet}",
        "sentiment": sentiment,
        "disposition": disposition,
        "extracted_data": {},
        "next_action": "Review call disposition in dashboard.",
        "model_used": "heuristic-fallback",
    }


async def _record_call_usage_in_redis(redis: Redis | None, call: Call) -> None:
    """Increment Redis monthly usage hash for hourly rollup into ``usage_records``."""
    if redis is None:
        return
    try:
        ref_time = call.started_at or call.created_at or utcnow()
        period_month = ref_time.strftime("%Y-%m")
        u_key = org_key(call.organization_id, "usage", period_month)
        await redis.hincrby(u_key, "total_calls", 1)
        await redis.hincrbyfloat(u_key, "total_minutes", round((call.duration_sec or 0) / 60.0, 4))
        await redis.hincrby(u_key, "groq_llm_tokens", int(call.groq_llm_tokens or 0))
        await redis.hincrbyfloat(u_key, "groq_stt_seconds", float(call.groq_stt_seconds or 0.0))
        await redis.hincrby(u_key, "groq_tts_chars", int(call.groq_tts_chars or 0))
        if call.tts_fallback_provider:
            await redis.hincrby(u_key, "tts_fallback_count", 1)
        await redis.expire(u_key, 60 * 60 * 24 * 45)  # 45 days retention
    except Exception:
        logger.warning("Failed to increment Redis usage counters for call %s", call.id, exc_info=True)


async def _analyze_call_async(
    call_id: str,
    db: AsyncSession,
    *,
    llm_router: LLMRouter | None = None,
    redis: Redis | None = None,
) -> dict[str, Any]:
    """
    Generate post-call summary, sentiment, and disposition for ``call_id``,
    save ``CallAnalysis``, update Redis/DB usage counters, and trigger customer webhooks.
    """
    call = (
        await db.execute(
            select(Call)
            .options(
                selectinload(Call.transcript),
                selectinload(Call.analysis),
                selectinload(Call.agent),
                selectinload(Call.contact),
            )
            .where(Call.id == call_id)
        )
    ).scalar_one_or_none()

    if call is None:
        return {"status": "NOT_FOUND", "call_id": call_id}

    transcript_text = _format_transcript_for_llm(call)
    analysis_data: dict[str, Any] | None = None

    if transcript_text:
        messages: list[ChatMessage] = [
            {"role": "system", "content": _ANALYSIS_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    f"Agent Name: {call.agent.name if call.agent else 'AI Agent'}\n"
                    f"Call Direction: {call.direction.value}\n"
                    f"Call Duration (sec): {call.duration_sec or 0}\n\n"
                    f"Transcript:\n{transcript_text}"
                ),
            },
        ]
        try:
            if llm_router is not None:
                llm_resp = await llm_router.chat(
                    messages,
                    temperature=0.2,
                    max_tokens=400,
                    response_format={"type": "json_object"},
                    user=call.agent_id,
                )
            else:
                async with task_ai_registry() as ai:
                    llm_resp = await ai.llm_router.chat(
                        messages,
                        temperature=0.2,
                        max_tokens=400,
                        response_format={"type": "json_object"},
                        user=call.agent_id,
                    )
            parsed = _parse_json_object(llm_resp.content)
            if parsed:
                call.groq_llm_tokens = (call.groq_llm_tokens or 0) + int(llm_resp.usage.total_tokens or 0)
                analysis_data = {
                    "summary": str(parsed.get("summary") or "").strip() or "Call completed.",
                    "sentiment": _normalize_sentiment(parsed.get("sentiment")),
                    "disposition": str(parsed.get("disposition") or "COMPLETED").strip().upper()[:255],
                    "extracted_data": parsed.get("extracted_data")
                    if isinstance(parsed.get("extracted_data"), dict)
                    else {},
                    "next_action": str(parsed.get("next_action") or "").strip() or None,
                    "model_used": f"{llm_resp.provider}:{llm_resp.model}"[:100],
                }
        except Exception as exc:
            logger.warning("LLM analysis failed for call %s, using fallback heuristic: %s", call.id, exc)

    if analysis_data is None:
        analysis_data = _fallback_heuristic_analysis(call, transcript_text)

    if call.analysis is None:
        analysis_row = CallAnalysis(
            id=new_id(),
            call_id=call.id,
            summary=analysis_data["summary"],
            sentiment=analysis_data["sentiment"],
            disposition=analysis_data["disposition"],
            extracted_data=analysis_data["extracted_data"],
            next_action=analysis_data["next_action"],
            groq_model_used=analysis_data["model_used"],
        )
        db.add(analysis_row)
        call.analysis = analysis_row
    else:
        call.analysis.summary = analysis_data["summary"]
        call.analysis.sentiment = analysis_data["sentiment"]
        call.analysis.disposition = analysis_data["disposition"]
        call.analysis.extracted_data = analysis_data["extracted_data"]
        call.analysis.next_action = analysis_data["next_action"]
        call.analysis.groq_model_used = analysis_data["model_used"]

    await db.commit()

    await _record_call_usage_in_redis(redis, call)

    event_type = "call.completed" if call.status == CallStatus.COMPLETED else "call.failed"
    await _dispatch_call_webhooks_async(call.id, event_type, db)

    return {
        "status": "ANALYZED",
        "call_id": call.id,
        "sentiment": analysis_data["sentiment"].value,
        "disposition": analysis_data["disposition"],
    }


async def _upload_recording_to_s3_async(
    call_id: str,
    source_recording_url: str | None,
    db: AsyncSession,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Download recording from Exotel/Twilio and upload to ``s3://<bucket>/recordings/<org>/<call>.mp3``."""
    call = (await db.execute(select(Call).where(Call.id == call_id))).scalar_one_or_none()
    if call is None:
        return {"status": "NOT_FOUND", "call_id": call_id}

    url = (source_recording_url or call.recording_url or "").strip()
    if not url or url.startswith("s3://"):
        return {"status": "SKIPPED", "call_id": call_id, "recording_url": url}

    auth: tuple[str, str] | None = None
    if "exotel.com" in url and settings.EXOTEL_API_KEY and settings.EXOTEL_API_TOKEN:
        auth = (
            settings.EXOTEL_API_KEY.get_secret_value(),
            settings.EXOTEL_API_TOKEN.get_secret_value(),
        )
    elif "twilio.com" in url and settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN:
        auth = (settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN.get_secret_value())

    try:
        if http_client is not None:
            resp = await http_client.get(url, auth=auth, timeout=30.0, follow_redirects=True)
        else:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                resp = await client.get(url, auth=auth)
        resp.raise_for_status()
        audio_bytes = resp.content
    except Exception as exc:
        logger.warning("Could not download recording for call %s from %s: %s", call_id, url, exc)
        return {"status": "DOWNLOAD_FAILED", "call_id": call_id, "error": str(exc)}

    s3_key = f"recordings/{call.organization_id}/{call.id}.mp3"
    try:
        import boto3  # type: ignore[import-not-found]

        client_kwargs: dict[str, Any] = {"region_name": settings.AWS_REGION}
        if settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY:
            client_kwargs["aws_access_key_id"] = settings.AWS_ACCESS_KEY_ID
            client_kwargs["aws_secret_access_key"] = settings.AWS_SECRET_ACCESS_KEY.get_secret_value()
        s3_client = boto3.client("s3", **client_kwargs)
        s3_client.put_object(
            Bucket=settings.AWS_S3_BUCKET,
            Key=s3_key,
            Body=audio_bytes,
            ContentType="audio/mpeg",
        )
        call.recording_url = f"s3://{settings.AWS_S3_BUCKET}/{s3_key}"
        call.updated_at = utcnow()
        await db.commit()
        return {"status": "UPLOADED", "call_id": call.id, "recording_url": call.recording_url}
    except Exception as exc:
        logger.warning("S3 recording upload skipped/failed for call %s (keeping provider URL): %s", call_id, exc)
        if not call.recording_url:
            call.recording_url = url
            await db.commit()
        return {"status": "FALLBACK_PROVIDER_URL", "call_id": call.id, "recording_url": call.recording_url}


async def _dispatch_call_webhooks_async(
    call_id: str,
    event_type: str,
    db: AsyncSession,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Create ``WebhookDelivery`` records for matching org endpoints and attempt immediate delivery."""
    call = (
        await db.execute(
            select(Call)
            .options(selectinload(Call.transcript), selectinload(Call.analysis))
            .where(Call.id == call_id)
        )
    ).scalar_one_or_none()
    if call is None:
        return {"status": "CALL_NOT_FOUND", "deliveries": 0}

    endpoints = list(
        (
            await db.execute(
                select(WebhookEndpoint).where(
                    WebhookEndpoint.organization_id == call.organization_id,
                    WebhookEndpoint.is_active.is_(True),
                )
            )
        ).scalars().all()
    )

    matching_endpoints = [
        ep
        for ep in endpoints
        if not ep.events or "*" in ep.events or event_type in ep.events
    ]
    if not matching_endpoints:
        return {"status": "NO_SUBSCRIBED_ENDPOINTS", "deliveries": 0}

    payload: dict[str, Any] = {
        "event": event_type,
        "timestamp": utcnow().isoformat(),
        "organization_id": call.organization_id,
        "call": {
            "id": call.id,
            "agent_id": call.agent_id,
            "contact_id": call.contact_id,
            "campaign_id": call.campaign_id,
            "direction": call.direction.value,
            "status": call.status.value,
            "from_number": call.from_number,
            "to_number": call.to_number,
            "duration_sec": call.duration_sec,
            "recording_url": call.recording_url,
            "started_at": call.started_at.isoformat() if call.started_at else None,
            "ended_at": call.ended_at.isoformat() if call.ended_at else None,
        },
        "analysis": {
            "summary": call.analysis.summary,
            "sentiment": call.analysis.sentiment.value if call.analysis and call.analysis.sentiment else None,
            "disposition": call.analysis.disposition,
            "extracted_data": call.analysis.extracted_data,
            "next_action": call.analysis.next_action,
        }
        if call.analysis
        else None,
        "transcript": {
            "raw_transcript": call.transcript.raw_transcript,
            "turns": call.transcript.turns,
        }
        if call.transcript
        else None,
    }

    delivery_ids: list[str] = []
    for ep in matching_endpoints:
        delivery = WebhookDelivery(
            id=new_id(),
            webhook_endpoint_id=ep.id,
            event_type=event_type,
            payload=payload,
            status=WebhookDeliveryStatus.PENDING,
            attempt_count=0,
        )
        db.add(delivery)
        delivery_ids.append(delivery.id)

    await db.commit()

    for d_id in delivery_ids:
        await _deliver_webhook_async(d_id, db, http_client=http_client)

    return {"status": "DISPATCHED", "deliveries": len(delivery_ids), "delivery_ids": delivery_ids}


async def _deliver_webhook_async(
    delivery_id: str,
    db: AsyncSession,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """
    Deliver a single ``WebhookDelivery`` with HMAC-SHA256 signing and exponential
    backoff ladder ``(1, 5, 30, 300, 1800)`` seconds (Section 10.8 & config.py).
    """
    delivery = (
        await db.execute(
            select(WebhookDelivery)
            .options(selectinload(WebhookDelivery.endpoint))
            .where(WebhookDelivery.id == delivery_id)
        )
    ).scalar_one_or_none()

    if delivery is None or delivery.endpoint is None:
        return {"status": "NOT_FOUND", "delivery_id": delivery_id}

    if delivery.status == WebhookDeliveryStatus.DELIVERED:
        return {"status": "ALREADY_DELIVERED", "delivery_id": delivery_id}

    endpoint = delivery.endpoint
    if not endpoint.is_active:
        delivery.status = WebhookDeliveryStatus.FAILED
        delivery.next_retry_at = None
        await db.commit()
        return {"status": "ENDPOINT_INACTIVE", "delivery_id": delivery_id}

    body_bytes = json.dumps(delivery.payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    try:
        signing_secret = decrypt_secret(endpoint.secret_encrypted)
    except Exception:
        signing_secret = endpoint.secret_encrypted

    signature = sign_webhook_payload(body_bytes, signing_secret)
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Vocai-Webhook/1.0",
        "X-Vocai-Event": delivery.event_type,
        "X-Vocai-Delivery-Id": delivery.id,
        "X-Vocai-Signature": signature,
    }

    delivery.attempt_count = (delivery.attempt_count or 0) + 1
    status_code: int | None = None
    delivered = False

    try:
        if http_client is not None:
            resp = await http_client.post(endpoint.url, content=body_bytes, headers=headers, timeout=10.0)
        else:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(endpoint.url, content=body_bytes, headers=headers)
        status_code = resp.status_code
        delivered = 200 <= status_code < 300
    except httpx.HTTPError as exc:
        logger.warning("Webhook delivery %s failed on attempt %d: %s", delivery.id, delivery.attempt_count, exc)

    delivery.last_response_code = status_code

    if delivered:
        delivery.status = WebhookDeliveryStatus.DELIVERED
        delivery.next_retry_at = None
        await db.commit()
        return {
            "status": WebhookDeliveryStatus.DELIVERED.value,
            "delivery_id": delivery.id,
            "attempt_count": delivery.attempt_count,
            "response_code": status_code,
        }

    # Exponential backoff ladder: (1, 5, 30, 300, 1800) seconds
    retry_idx = delivery.attempt_count - 1
    if retry_idx < len(WEBHOOK_RETRY_DELAYS_SECONDS):
        delay_seconds = WEBHOOK_RETRY_DELAYS_SECONDS[retry_idx]
        delivery.status = WebhookDeliveryStatus.RETRYING
        delivery.next_retry_at = utcnow() + timedelta(seconds=delay_seconds)
        await db.commit()
        deliver_webhook_task.apply_async(args=[delivery.id], countdown=delay_seconds, queue="webhooks")
        return {
            "status": WebhookDeliveryStatus.RETRYING.value,
            "delivery_id": delivery.id,
            "attempt_count": delivery.attempt_count,
            "next_retry_in_seconds": delay_seconds,
        }

    delivery.status = WebhookDeliveryStatus.FAILED
    delivery.next_retry_at = None
    await db.commit()
    return {
        "status": WebhookDeliveryStatus.FAILED.value,
        "delivery_id": delivery.id,
        "attempt_count": delivery.attempt_count,
        "response_code": status_code,
    }


async def _retry_pending_webhooks_async(
    db: AsyncSession,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, int]:
    now = utcnow()
    due_deliveries = list(
        (
            await db.execute(
                select(WebhookDelivery)
                .where(
                    WebhookDelivery.status.in_([WebhookDeliveryStatus.PENDING, WebhookDeliveryStatus.RETRYING]),
                    or_(WebhookDelivery.next_retry_at.is_(None), WebhookDelivery.next_retry_at <= now),
                )
                .order_by(WebhookDelivery.next_retry_at.asc().nullsfirst())
                .limit(50)
            )
        ).scalars().all()
    )
    processed = 0
    for d in due_deliveries:
        await _deliver_webhook_async(d.id, db, http_client=http_client)
        processed += 1
    return {"retried_deliveries": processed}


@celery_app.task(name="app.tasks.post_call_tasks.analyze_call", queue="ai")
def analyze_call(call_id: str) -> dict[str, Any]:
    """Celery task: run post-call Gemini analysis, update usage, and fire webhooks."""

    async def _runner() -> dict[str, Any]:
        async with task_session() as db, task_redis() as r:
            return await _analyze_call_async(call_id, db, redis=r)

    return run_async(_runner())


@celery_app.task(name="app.tasks.post_call_tasks.upload_recording_to_s3", queue="ai")
def upload_recording_to_s3(call_id: str, source_recording_url: str | None = None) -> dict[str, Any]:
    """Celery task: download provider recording and upload to AWS S3."""

    async def _runner() -> dict[str, Any]:
        async with task_session() as db:
            return await _upload_recording_to_s3_async(call_id, source_recording_url, db)

    return run_async(_runner())


@celery_app.task(name="app.tasks.post_call_tasks.dispatch_call_webhooks", queue="webhooks")
def dispatch_call_webhooks(call_id: str, event_type: str = "call.completed") -> dict[str, Any]:
    """Celery task: create and dispatch webhook deliveries for a call event."""

    async def _runner() -> dict[str, Any]:
        async with task_session() as db:
            return await _dispatch_call_webhooks_async(call_id, event_type, db)

    return run_async(_runner())


@celery_app.task(name="app.tasks.post_call_tasks.deliver_webhook_task", queue="webhooks")
def deliver_webhook_task(delivery_id: str) -> dict[str, Any]:
    """Celery task: execute a single webhook delivery attempt."""

    async def _runner() -> dict[str, Any]:
        async with task_session() as db:
            return await _deliver_webhook_async(delivery_id, db)

    return run_async(_runner())


@celery_app.task(name="app.tasks.post_call_tasks.retry_pending_webhooks", queue="webhooks")
def retry_pending_webhooks() -> dict[str, int]:
    """Celery Beat task: scan and retry due PENDING/RETRYING webhook deliveries."""

    async def _runner() -> dict[str, int]:
        async with task_session() as db:
            return await _retry_pending_webhooks_async(db)

    return run_async(_runner())


# Alias for Section 2 naming compatibility
generate_summary = analyze_call
webhook_dispatch = dispatch_call_webhooks
