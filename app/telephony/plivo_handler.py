"""
Plivo telephony integration (Tertiary provider).

Handles:
  1. ``POST /webhooks/plivo/voice`` — Returns Plivo ``<Stream>`` XML for
     bidirectional 8kHz mulaw audio over ``wss://<host>/voice/ws/{call_id}``.
  2. ``POST /webhooks/plivo/status`` — Updates call status, duration, and
     triggers post-call tasks.
  3. ``dial_plivo_outbound()`` — Initiates outbound Plivo calls with Redis CPS
     rate limiting.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
import httpx
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.exceptions import AppError
from app.core.time import utcnow
from app.database import get_db
from app.models import Call
from app.models.enums import CallStatus
from app.redis_client import get_redis, global_key
from app.services.rate_limiter import SlidingWindowRateLimiter
from app.telephony.exotel_handler import (
    extract_webhook_params,
    handle_provider_status_update,
    map_exotel_status,
    register_live_call_in_redis,
    release_provider_call_slot,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks/plivo", tags=["Telephony - Plivo"])


def build_plivo_stream_xml(call_id: str) -> str:
    ws_url = f"{settings.voice_ws_base_url}/voice/ws/{call_id}"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        f'  <Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">{ws_url}</Stream>\n'
        "</Response>"
    )


@router.api_route(
    "/voice",
    methods=["GET", "POST"],
    summary="Plivo answer webhook returning bidirectional audio stream XML",
)
async def plivo_voice_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> Response:
    params = await extract_webhook_params(request)
    call_uuid = str(params.get("CallUUID") or "").strip() or None
    call_id = str(params.get("call_id") or "").strip() or None

    call: Call | None = None
    if call_id:
        call = (await db.execute(select(Call).where(Call.id == call_id))).scalar_one_or_none()
    if call is None and call_uuid:
        call = (await db.execute(select(Call).where(Call.telephony_call_sid == call_uuid))).scalar_one_or_none()

    if call is not None:
        if call_uuid and not call.telephony_call_sid:
            call.telephony_call_sid = call_uuid
        call.status = CallStatus.IN_PROGRESS
        if call.started_at is None:
            call.started_at = utcnow()
        await db.commit()
        await register_live_call_in_redis(redis, call)
        return Response(content=build_plivo_stream_xml(call.id), media_type="application/xml")

    raise AppError("Unknown Plivo call", status_code=404, code="CALL_NOT_FOUND")


@router.post("/status", summary="Plivo hangup / status callback")
async def plivo_status_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict[str, Any]:
    params = await extract_webhook_params(request)
    call_uuid = str(params.get("CallUUID") or "").strip() or None
    call_id = str(params.get("call_id") or "").strip() or None
    raw_status = str(params.get("CallStatus") or params.get("HangupCause") or "completed")
    recording_url = str(params.get("RecordUrl") or "").strip() or None
    raw_duration = params.get("Duration") or params.get("BillDuration")
    duration_sec: int | None = None
    if raw_duration is not None:
        try:
            duration_sec = max(0, int(float(str(raw_duration))))
        except (ValueError, TypeError):
            duration_sec = None

    mapped_status = map_exotel_status(raw_status)
    call = await handle_provider_status_update(
        db,
        redis,
        provider="plivo",
        call_sid=call_uuid,
        call_id=call_id,
        mapped_status=mapped_status,
        duration_sec=duration_sec,
        recording_url=recording_url,
        end_reason=raw_status,
    )
    return {"ok": True, "call_id": call.id if call else call_id, "status": mapped_status.value}


async def dial_plivo_outbound(
    *,
    call_id: str,
    to_number: str,
    from_number: str,
    redis: Redis | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> str:
    """Initiate an outbound call via Plivo's REST API with Redis CPS rate limiting."""
    if not settings.PLIVO_AUTH_ID or not settings.PLIVO_AUTH_TOKEN:
        raise AppError(
            "Plivo credentials (PLIVO_AUTH_ID, PLIVO_AUTH_TOKEN) are not configured",
            status_code=503,
            code="PLIVO_NOT_CONFIGURED",
        )

    if redis is not None:
        limiter = SlidingWindowRateLimiter(redis)
        cps_result = await limiter.hit(
            global_key("cps", "plivo"),
            limit=settings.provider_cps("plivo"),
            window_seconds=1,
        )
        if not cps_result.allowed:
            raise AppError(
                f"Plivo CPS rate limit ({cps_result.limit}/s) reached; retry in {cps_result.retry_after_seconds}s",
                status_code=429,
                code="PROVIDER_CPS_LIMIT",
            )

    answer_url = f"{settings.TWILIO_WEBHOOK_BASE_URL}/webhooks/plivo/voice?call_id={call_id}"
    hangup_url = f"{settings.TWILIO_WEBHOOK_BASE_URL}/webhooks/plivo/status?call_id={call_id}"
    api_url = f"https://api.plivo.com/v1/Account/{settings.PLIVO_AUTH_ID}/Call/"

    json_payload = {
        "from": from_number,
        "to": to_number,
        "answer_url": answer_url,
        "hangup_url": hangup_url,
    }
    auth = (settings.PLIVO_AUTH_ID, settings.PLIVO_AUTH_TOKEN.get_secret_value())

    try:
        if http_client is not None:
            response = await http_client.post(api_url, json=json_payload, auth=auth, timeout=15.0)
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(api_url, json=json_payload, auth=auth)
    except httpx.HTTPError as exc:
        if redis is not None:
            await release_provider_call_slot(redis, "plivo")
        raise AppError(f"Plivo API transport error: {exc}", status_code=502, code="PLIVO_API_ERROR") from exc

    if response.status_code >= 400:
        if redis is not None:
            await release_provider_call_slot(redis, "plivo")
        raise AppError(
            f"Plivo outbound call failed (HTTP {response.status_code}): {response.text[:300]}",
            status_code=502,
            code="PLIVO_API_ERROR",
        )

    data = response.json()
    sid = str(data.get("request_uuid") or "").strip()
    if not sid:
        raise AppError("Plivo response missing request_uuid", status_code=502, code="PLIVO_API_ERROR")
    return sid
