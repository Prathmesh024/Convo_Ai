"""
Twilio telephony integration (Media Streams WebSocket + Status callbacks).

Handles:
  1. ``POST /webhooks/twilio/voice`` — Returns TwiML ``<Connect><Stream>`` XML
     directing Twilio Media Streams to ``wss://<host>/voice/ws/{call_id}``.
  2. ``POST /webhooks/twilio/status`` — Status callback updating ``Call`` and
     ``CampaignContact`` state, releasing Redis concurrency slots, and queuing
     post-call AI analysis.
  3. ``dial_twilio_outbound()`` — Initiates outbound Twilio calls with Redis CPS
     rate limiting.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
import httpx
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.core.exceptions import AppError, NotFoundError
from app.core.ids import new_id
from app.core.time import utcnow
from app.database import get_db
from app.models import Agent, Call, CampaignContact, Contact, PhoneNumber
from app.models.enums import (
    AgentStatus,
    CallDirection,
    CallStatus,
    CampaignContactStatus,
    PhoneNumberDirection,
)
from app.redis_client import get_redis, global_key
from app.services.plan_limit_service import PlanLimitService
from app.services.rate_limiter import SlidingWindowRateLimiter
from app.telephony.exotel_handler import (
    extract_webhook_params,
    handle_provider_status_update,
    map_exotel_status,
    normalize_indian_e164,
    register_live_call_in_redis,
    release_provider_call_slot,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks/twilio", tags=["Telephony - Twilio"])


def verify_twilio_signature(
    url: str,
    params: dict[str, Any],
    signature: str | None,
    auth_token: str,
) -> bool:
    """Validate ``X-Twilio-Signature`` (HMAC-SHA1 over URL + sorted POST parameters)."""
    if not signature or not auth_token:
        return False
    s = url
    for key in sorted(params.keys()):
        s += f"{key}{params[key]}"
    digest = hmac.new(auth_token.encode("utf-8"), s.encode("utf-8"), hashlib.sha1).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature.strip())


def build_twiml_stream_xml(call_id: str) -> str:
    """Generate TwiML ``<Connect><Stream>`` XML for ``/voice/ws/{call_id}``."""
    ws_url = f"{settings.voice_ws_base_url}/voice/ws/{call_id}"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        "  <Connect>\n"
        f'    <Stream url="{ws_url}">\n'
        f'      <Parameter name="call_id" value="{call_id}" />\n'
        "    </Stream>\n"
        "  </Connect>\n"
        "</Response>"
    )


@router.api_route(
    "/voice",
    methods=["GET", "POST"],
    summary="Twilio voice webhook returning TwiML Media Stream instructions",
)
async def twilio_voice_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> Response:
    params = await extract_webhook_params(request)
    call_sid = str(params.get("CallSid") or "").strip() or None
    call_id = str(params.get("call_id") or "").strip() or None
    raw_from = str(params.get("From") or "").strip()
    raw_to = str(params.get("To") or "").strip()
    from_e164 = normalize_indian_e164(raw_from) or raw_from
    to_e164 = normalize_indian_e164(raw_to) or raw_to
    now = utcnow()

    existing_call: Call | None = None
    if call_id:
        existing_call = (
            await db.execute(
                select(Call)
                .options(selectinload(Call.agent), selectinload(Call.contact), selectinload(Call.campaign))
                .where(Call.id == call_id)
            )
        ).scalar_one_or_none()
    if existing_call is None and call_sid:
        existing_call = (
            await db.execute(
                select(Call)
                .options(selectinload(Call.agent), selectinload(Call.contact), selectinload(Call.campaign))
                .where(Call.telephony_call_sid == call_sid)
            )
        ).scalar_one_or_none()

    if existing_call is not None:
        if call_sid and not existing_call.telephony_call_sid:
            existing_call.telephony_call_sid = call_sid
        existing_call.status = CallStatus.IN_PROGRESS
        if existing_call.started_at is None:
            existing_call.started_at = now
        existing_call.updated_at = now
        if existing_call.campaign_id:
            cc = (
                await db.execute(select(CampaignContact).where(CampaignContact.call_id == existing_call.id))
            ).scalar_one_or_none()
            if cc is not None:
                cc.status = CampaignContactStatus.IN_PROGRESS
                cc.updated_at = now
        await db.commit()
        await register_live_call_in_redis(
            redis,
            existing_call,
            agent_name=existing_call.agent.name if existing_call.agent else None,
            contact_name=existing_call.contact.name if existing_call.contact else None,
            campaign_name=existing_call.campaign.name if existing_call.campaign else None,
        )
        return Response(content=build_twiml_stream_xml(existing_call.id), media_type="application/xml")

    if not to_e164:
        raise AppError("Missing destination phone number (To)", status_code=400, code="INVALID_TWILIO_WEBHOOK")

    phone = (
        await db.execute(
            select(PhoneNumber).where(PhoneNumber.number == to_e164, PhoneNumber.is_active.is_(True))
        )
    ).scalar_one_or_none()
    if phone is None:
        raise NotFoundError(f"Phone number {to_e164} is not registered")
    if phone.direction == PhoneNumberDirection.OUTBOUND:
        raise AppError(f"Phone number {to_e164} does not accept inbound calls", status_code=403, code="INBOUND_DISABLED")
    if not phone.agent_id:
        raise AppError(f"No agent assigned to {to_e164}", status_code=422, code="AGENT_NOT_ASSIGNED")

    agent = (
        await db.execute(
            select(Agent).where(
                Agent.id == phone.agent_id,
                Agent.organization_id == phone.organization_id,
                Agent.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if agent is None or agent.status == AgentStatus.ARCHIVED:
        raise NotFoundError("Assigned agent is not active")

    guard = PlanLimitService(db, redis)
    await guard.check_concurrent_calls(phone.organization_id)

    contact: Contact | None = None
    if from_e164:
        contact = (
            await db.execute(
                select(Contact).where(
                    Contact.organization_id == phone.organization_id,
                    Contact.phone_number == from_e164,
                    Contact.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()

    inbound_call = Call(
        id=new_id(),
        organization_id=phone.organization_id,
        agent_id=agent.id,
        contact_id=contact.id if contact else None,
        phone_number_id=phone.id,
        direction=CallDirection.INBOUND,
        status=CallStatus.IN_PROGRESS,
        from_number=from_e164 or "unknown",
        to_number=phone.number,
        telephony_call_sid=call_sid,
        started_at=now,
    )
    db.add(inbound_call)
    await db.commit()

    await register_live_call_in_redis(
        redis,
        inbound_call,
        agent_name=agent.name,
        contact_name=contact.name if contact else None,
    )
    return Response(content=build_twiml_stream_xml(inbound_call.id), media_type="application/xml")


@router.post("/status", summary="Twilio call status callback")
async def twilio_status_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict[str, Any]:
    params = await extract_webhook_params(request)
    call_sid = str(params.get("CallSid") or "").strip() or None
    call_id = str(params.get("call_id") or "").strip() or None
    raw_status = str(params.get("CallStatus") or params.get("Status") or "completed")
    recording_url = str(params.get("RecordingUrl") or "").strip() or None
    raw_duration = params.get("CallDuration") or params.get("Duration")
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
        provider="twilio",
        call_sid=call_sid,
        call_id=call_id,
        mapped_status=mapped_status,
        duration_sec=duration_sec,
        recording_url=recording_url,
        end_reason=raw_status,
    )
    return {"ok": True, "call_id": call.id if call else call_id, "status": mapped_status.value}


async def dial_twilio_outbound(
    *,
    call_id: str,
    to_number: str,
    from_number: str,
    record: bool = True,
    db: AsyncSession | None = None,
    redis: Redis | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> str:
    """Initiate an outbound call via Twilio's REST API with Redis CPS rate limiting."""
    if not settings.TWILIO_ACCOUNT_SID or not settings.TWILIO_AUTH_TOKEN:
        raise AppError(
            "Twilio credentials (TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN) are not configured",
            status_code=503,
            code="TWILIO_NOT_CONFIGURED",
        )

    if redis is not None:
        limiter = SlidingWindowRateLimiter(redis)
        cps_result = await limiter.hit(
            global_key("cps", "twilio"),
            limit=settings.provider_cps("twilio"),
            window_seconds=1,
        )
        if not cps_result.allowed:
            raise AppError(
                f"Twilio CPS rate limit ({cps_result.limit}/s) reached; retry in {cps_result.retry_after_seconds}s",
                status_code=429,
                code="PROVIDER_CPS_LIMIT",
            )

        global_conc_key = global_key("concurrent_calls", "twilio")
        current_global = await redis.incr(global_conc_key)
        await redis.expire(global_conc_key, settings.CALL_SLOT_TTL_SECONDS)
        if current_global > settings.provider_max_concurrent_calls("twilio"):
            await redis.decr(global_conc_key)
            raise AppError(
                "Twilio global concurrent call ceiling reached on this instance",
                status_code=429,
                code="PROVIDER_CONCURRENCY_LIMIT",
            )

    # Check minute quota reservation for outbound call if db and redis are provided
    if db is not None and redis is not None:
        call_row = (await db.execute(select(Call).where(Call.id == call_id))).scalar_one_or_none()
        if call_row is not None:
            from app.services.quota_meter_service import QuotaMeterService, finalize_call_usage
            quota_service = QuotaMeterService(redis)
            allowed, lease_res = await quota_service.reserve_for_new_call(
                call_row.organization_id,
                call_id,
                db=db,
            )
            if not allowed:
                logger.warning(
                    "Outbound Twilio call %s blocked: quota exhausted for org %s (status=%s)",
                    call_id, call_row.organization_id, lease_res.status,
                )
                await release_provider_call_slot(redis, "twilio")
                call_row.status = CallStatus.FAILED
                call_row.ended_at = utcnow()
                call_row.end_reason = "quota_exhausted"
                call_row.duration_sec = 0
                await db.commit()
                await finalize_call_usage(call_id, call_row.organization_id, 0, source="quota_blocked_outbound", redis_client=redis, db=db)
                raise AppError(
                    "Monthly calling minutes quota has been exhausted. Outbound call blocked.",
                    status_code=402,
                    code="QUOTA_EXHAUSTED",
                )


    voice_url = f"{settings.TWILIO_WEBHOOK_BASE_URL}/webhooks/twilio/voice?call_id={call_id}"
    status_url = f"{settings.TWILIO_WEBHOOK_BASE_URL}/webhooks/twilio/status?call_id={call_id}"
    api_url = f"https://api.twilio.com/2010-04-01/Accounts/{settings.TWILIO_ACCOUNT_SID}/Calls.json"

    form_data = {
        "To": to_number,
        "From": from_number,
        "Url": voice_url,
        "StatusCallback": status_url,
        "StatusCallbackEvent": "completed",
        "Record": "true" if record else "false",
    }
    auth = (settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN.get_secret_value())

    try:
        if http_client is not None:
            response = await http_client.post(api_url, data=form_data, auth=auth, timeout=15.0)
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(api_url, data=form_data, auth=auth)
    except httpx.HTTPError as exc:
        if redis is not None:
            await release_provider_call_slot(redis, "twilio")
        raise AppError(f"Twilio API transport error: {exc}", status_code=502, code="TWILIO_API_ERROR") from exc

    if response.status_code >= 400:
        if redis is not None:
            await release_provider_call_slot(redis, "twilio")
        raise AppError(
            f"Twilio outbound call failed (HTTP {response.status_code}): {response.text[:300]}",
            status_code=502,
            code="TWILIO_API_ERROR",
        )

    data = response.json()
    sid = str(data.get("sid") or "").strip()
    if not sid:
        if redis is not None:
            await release_provider_call_slot(redis, "twilio")
        raise AppError("Twilio response missing CallSid", status_code=502, code="TWILIO_API_ERROR")
    return sid
