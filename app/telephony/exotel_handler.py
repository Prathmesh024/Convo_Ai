"""
Exotel telephony integration (Primary provider for India +91).

Handles:
  1. ``GET/POST /webhooks/exotel/passthru`` — Exotel Voicebot / Passthru applet
     webhook for both inbound ExoPhone calls and outbound campaign/API calls.
     Returns the real-time WebSocket stream endpoint ``wss://<host>/voice/ws/{call_id}``.
  2. ``POST /webhooks/exotel/status`` — Exotel terminal/status callback. Updates
     call status, duration, campaign contact state, releases Redis concurrency
     slots, and triggers post-call Gemini analysis + S3 recording archival.
  3. ``dial_exotel_outbound()`` — Initiates an outbound Exotel call via
     ``/v1/Accounts/{sid}/Calls/connect.json`` with Redis CPS rate limiting and
     ``ExotelContact`` virtual-number (ExoPhone) resolution.
"""

from __future__ import annotations

from datetime import timedelta
import json
import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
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
from app.models import (
    Agent,
    Call,
    Campaign,
    CampaignContact,
    Contact,
    ExotelContact,
    PhoneNumber,
)
from app.models.enums import (
    AgentStatus,
    CallDirection,
    CallStatus,
    CampaignContactStatus,
    CampaignStatus,
    PhoneNumberDirection,
)
from app.redis_client import get_redis, global_key
from app.services.plan_limit_service import PlanLimitError, PlanLimitService
from app.services.rate_limiter import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks/exotel", tags=["Telephony - Exotel"])

TERMINAL_CALL_STATUSES: frozenset[CallStatus] = frozenset(
    {
        CallStatus.COMPLETED,
        CallStatus.FAILED,
        CallStatus.NO_ANSWER,
        CallStatus.BUSY,
        CallStatus.TRANSFERRED,
    }
)


def normalize_indian_e164(raw_phone: str | None) -> str:
    """Normalize Exotel / Indian phone numbers (e.g. ``09876543210``) to E.164 (``+919876543210``)."""
    if not raw_phone:
        return ""
    cleaned = re.sub(r"[\s\-\(\)\.]+", "", str(raw_phone).strip())
    if not cleaned:
        return ""
    if cleaned.startswith("+"):
        digits = re.sub(r"\D", "", cleaned[1:])
        return f"+{digits}" if digits else ""
    digits = re.sub(r"\D", "", cleaned)
    if not digits:
        return ""
    # Exotel frequently prefixes 10-digit Indian mobile/STD numbers with a leading '0' (11 digits)
    if len(digits) == 11 and digits.startswith("0"):
        return f"+91{digits[1:]}"
    if len(digits) == 10:
        return f"+91{digits}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"+{digits}"
    return f"+{digits}"


def map_exotel_status(raw_status: str | None) -> CallStatus:
    """Translate Exotel CallStatus strings into Vocai ``CallStatus`` enum values."""
    if not raw_status:
        return CallStatus.IN_PROGRESS
    norm = raw_status.strip().lower().replace("_", "-")
    mapping: dict[str, CallStatus] = {
        "queued": CallStatus.QUEUED,
        "initiated": CallStatus.DIALING,
        "dialing": CallStatus.DIALING,
        "ringing": CallStatus.RINGING,
        "in-progress": CallStatus.IN_PROGRESS,
        "answered": CallStatus.IN_PROGRESS,
        "completed": CallStatus.COMPLETED,
        "busy": CallStatus.BUSY,
        "no-answer": CallStatus.NO_ANSWER,
        "unanswered": CallStatus.NO_ANSWER,
        "missed": CallStatus.NO_ANSWER,
        "failed": CallStatus.FAILED,
        "canceled": CallStatus.FAILED,
        "cancelled": CallStatus.FAILED,
        "transferred": CallStatus.TRANSFERRED,
    }
    return mapping.get(norm, CallStatus.FAILED)


async def extract_webhook_params(request: Request) -> dict[str, Any]:
    """Extract parameters uniformly from query string, form-urlencoded, or JSON body."""
    params: dict[str, Any] = dict(request.query_params)
    if request.method in ("POST", "PUT", "PATCH"):
        content_type = (request.headers.get("content-type") or "").lower()
        try:
            if "application/json" in content_type:
                body = await request.json()
                if isinstance(body, dict):
                    params.update(body)
            else:
                form = await request.form()
                for k, v in form.multi_items():
                    params[k] = v
        except Exception:
            pass
    return params


async def register_live_call_in_redis(
    redis: Redis,
    call: Call,
    *,
    agent_name: str | None = None,
    contact_name: str | None = None,
    campaign_name: str | None = None,
) -> None:
    """Track active call in ``org:{org_id}:live_calls`` for the Live Calls dashboard."""
    try:
        live_key = f"org:{call.organization_id}:live_calls"
        payload = json.dumps(
            {
                "id": call.id,
                "agent_id": call.agent_id,
                "agent_name": agent_name,
                "campaign_id": call.campaign_id,
                "campaign_name": campaign_name,
                "contact_id": call.contact_id,
                "contact_name": contact_name,
                "direction": call.direction.value,
                "status": call.status.value,
                "from_number": call.from_number,
                "to_number": call.to_number,
                "started_at": (call.started_at or utcnow()).isoformat(),
            }
        )
        await redis.hset(live_key, call.id, payload)
        await redis.expire(live_key, settings.CALL_SLOT_TTL_SECONDS)
    except Exception:
        logger.warning("Failed to write live call %s to Redis", call.id, exc_info=True)


async def remove_live_call_from_redis(redis: Redis, organization_id: str, call_id: str) -> None:
    """Remove a completed/terminated call from ``org:{org_id}:live_calls``."""
    try:
        await redis.hdel(f"org:{organization_id}:live_calls", call_id)
    except Exception:
        logger.warning("Failed to remove live call %s from Redis", call_id, exc_info=True)


async def release_provider_call_slot(redis: Redis, provider: str) -> None:
    """Decrement the global provider concurrency counter if positive."""
    try:
        key = global_key("concurrent_calls", provider)
        current = await redis.get(key)
        if current is not None and int(current) > 0:
            await redis.decr(key)
    except Exception:
        logger.warning("Failed to decrement global concurrency counter for %s", provider, exc_info=True)


async def handle_provider_status_update(
    db: AsyncSession,
    redis: Redis,
    *,
    provider: str,
    call_sid: str | None,
    call_id: str | None,
    mapped_status: CallStatus,
    duration_sec: int | None = None,
    recording_url: str | None = None,
    end_reason: str | None = None,
) -> Call | None:
    """Shared status transition handler for Exotel, Twilio, and Plivo callbacks."""
    stmt = select(Call).options(selectinload(Call.campaign))
    if call_id:
        stmt = stmt.where(Call.id == call_id)
    elif call_sid:
        stmt = stmt.where(Call.telephony_call_sid == call_sid)
    else:
        return None

    call = (await db.execute(stmt)).scalar_one_or_none()
    if call is None and call_id and call_sid:
        # Fallback lookup by telephony_call_sid if CustomField wasn't our call_id
        call = (
            await db.execute(
                select(Call).options(selectinload(Call.campaign)).where(Call.telephony_call_sid == call_sid)
            )
        ).scalar_one_or_none()
    if call is None:
        logger.warning("Status webhook for unknown call (sid=%s, call_id=%s)", call_sid, call_id)
        return None

    was_terminal = call.status in TERMINAL_CALL_STATUSES
    now = utcnow()

    if call_sid and not call.telephony_call_sid:
        call.telephony_call_sid = call_sid

    call.status = mapped_status
    call.updated_at = now

    if mapped_status == CallStatus.IN_PROGRESS and call.started_at is None:
        call.started_at = now

    if recording_url:
        call.recording_url = recording_url

    if end_reason:
        # Preserve quota_exhausted if quota was the cause of call termination
        if call.end_reason != "quota_exhausted":
            call.end_reason = end_reason[:100]

    if mapped_status in TERMINAL_CALL_STATUSES:
        if call.ended_at is None:
            call.ended_at = now
            if call.started_at and call.ended_at < call.started_at:
                call.ended_at = call.started_at
        if duration_sec is not None and duration_sec >= 0:
            call.duration_sec = duration_sec
        elif call.duration_sec is None and call.started_at and call.ended_at:
            call.duration_sec = max(0, int((call.ended_at - call.started_at).total_seconds()))

        # Update CampaignContact state if this call belongs to a campaign
        await _sync_campaign_contact_on_terminal(db, call, mapped_status, now)

        # Settle quota with authoritative duration from provider callback
        from app.services.quota_meter_service import finalize_call_usage
        authoritative_seconds = call.duration_sec or 0
        await finalize_call_usage(
            call.id,
            call.organization_id,
            authoritative_seconds,
            source=provider,
            redis_client=redis,
            db=db,
        )

    await db.commit()

    if mapped_status == CallStatus.IN_PROGRESS:
        await register_live_call_in_redis(redis, call)
    elif mapped_status in TERMINAL_CALL_STATUSES and not was_terminal:
        await remove_live_call_from_redis(redis, call.organization_id, call.id)
        await PlanLimitService.release_call_slot(redis, call.organization_id)
        await release_provider_call_slot(redis, provider)

        # Trigger background post-call tasks
        try:
            from app.tasks.post_call_tasks import analyze_call, upload_recording_to_s3

            if recording_url and not recording_url.startswith("s3://"):
                upload_recording_to_s3.delay(call.id, recording_url)
            analyze_call.delay(call.id)
        except Exception:
            logger.warning("Could not enqueue post-call tasks for call %s", call.id, exc_info=True)

    return call


async def _sync_campaign_contact_on_terminal(
    db: AsyncSession,
    call: Call,
    mapped_status: CallStatus,
    now: Any,
) -> None:
    """Update CampaignContact and Campaign counters/retry schedule when a campaign call finishes."""
    if not call.campaign_id:
        return

    cc_stmt = select(CampaignContact).where(CampaignContact.call_id == call.id)
    cc = (await db.execute(cc_stmt)).scalar_one_or_none()
    if cc is None and call.contact_id:
        cc_stmt = select(CampaignContact).where(
            CampaignContact.campaign_id == call.campaign_id,
            CampaignContact.contact_id == call.contact_id,
        )
        cc = (await db.execute(cc_stmt)).scalar_one_or_none()
    if cc is None:
        return

    campaign = call.campaign
    if campaign is None:
        campaign = (await db.execute(select(Campaign).where(Campaign.id == call.campaign_id))).scalar_one_or_none()

    if mapped_status == CallStatus.COMPLETED:
        if cc.status != CampaignContactStatus.COMPLETED:
            cc.status = CampaignContactStatus.COMPLETED
            cc.updated_at = now
            if campaign is not None:
                campaign.completed_contacts = (campaign.completed_contacts or 0) + 1
                campaign.updated_at = now
        return

    # Retryable outcomes: NO_ANSWER, BUSY, FAILED
    retry_cfg = (campaign.retry_config if campaign and isinstance(campaign.retry_config, dict) else {}) or {}
    max_retries = int(retry_cfg.get("max_retries", 2))
    interval_min = max(1, int(retry_cfg.get("interval_min", 30)))

    if cc.attempt_count <= max_retries:
        cc.status = CampaignContactStatus.QUEUED
        cc.next_attempt_at = now + timedelta(minutes=interval_min)
        cc.updated_at = now
    else:
        status_map = {
            CallStatus.NO_ANSWER: CampaignContactStatus.NO_ANSWER,
            CallStatus.BUSY: CampaignContactStatus.BUSY,
        }
        cc.status = status_map.get(mapped_status, CampaignContactStatus.FAILED)
        cc.updated_at = now


def _build_exotel_stream_response(call_id: str, response_format: str = "json") -> Response:
    """Return the WebSocket stream URL for Exotel's Voicebot / Stream Applet."""
    ws_url = f"{settings.voice_ws_base_url}/voice/ws/{call_id}"
    if response_format.lower() == "xml":
        xml_body = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            f'  <Connect><Stream url="{ws_url}" /></Connect>\n'
            "</Response>"
        )
        return Response(content=xml_body, media_type="application/xml")
    return JSONResponse(
        content={
            "url": ws_url,
            "websocket_url": ws_url,
            "call_id": call_id,
            "sample_rate": 8000,
            "encoding": "pcm_mulaw",
        }
    )


@router.api_route(
    "/passthru",
    methods=["GET", "POST"],
    summary="Exotel Passthru / Voicebot webhook for inbound and outbound calls",
)
async def exotel_passthru_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> Response:
    params = await extract_webhook_params(request)
    call_sid = str(params.get("CallSid") or params.get("call_sid") or "").strip() or None
    raw_from = str(params.get("From") or params.get("CallFrom") or params.get("from") or "").strip()
    raw_to = str(params.get("To") or params.get("CallTo") or params.get("to") or "").strip()
    custom_field = str(params.get("CustomField") or params.get("call_id") or "").strip() or None
    response_format = str(params.get("format") or "json")

    from_e164 = normalize_indian_e164(raw_from) or raw_from
    to_e164 = normalize_indian_e164(raw_to) or raw_to
    now = utcnow()

    # 1. Outbound or pre-created call identified by CustomField (call_id) or CallSid
    existing_call: Call | None = None
    if custom_field:
        existing_call = (
            await db.execute(
                select(Call)
                .options(selectinload(Call.agent), selectinload(Call.contact), selectinload(Call.campaign))
                .where(Call.id == custom_field)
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
        return _build_exotel_stream_response(existing_call.id, response_format)

    # 2. Inbound call to an ExoPhone virtual number
    if not to_e164:
        raise AppError("Missing destination ExoPhone number (To / CallTo)", status_code=400, code="INVALID_EXOTEL_WEBHOOK")

    phone = (
        await db.execute(
            select(PhoneNumber).where(
                PhoneNumber.number == to_e164,
                PhoneNumber.is_active.is_(True),
            )
        )
    ).scalar_one_or_none()

    if phone is None:
        raise NotFoundError(f"Active ExoPhone {to_e164} is not registered on Vocai")

    if phone.direction == PhoneNumberDirection.OUTBOUND:
        raise AppError(f"ExoPhone {to_e164} is configured for outbound calls only", status_code=403, code="INBOUND_DISABLED")

    if not phone.agent_id:
        raise AppError(f"No AI agent is assigned to ExoPhone {to_e164}", status_code=422, code="AGENT_NOT_ASSIGNED")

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
        raise NotFoundError("Assigned AI agent is not active")

    # Enforce tenant concurrency limit
    guard = PlanLimitService(db, redis)
    try:
        await guard.check_concurrent_calls(phone.organization_id)
    except PlanLimitError as exc:
        logger.warning("Inbound Exotel call rejected due to concurrency limit for org %s", phone.organization_id)
        raise exc

    # Resolve caller contact if already in CRM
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
    return _build_exotel_stream_response(inbound_call.id, response_format)


@router.post("/status", summary="Exotel call status and recording callback")
async def exotel_status_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict[str, Any]:
    params = await extract_webhook_params(request)
    call_sid = str(params.get("CallSid") or params.get("call_sid") or "").strip() or None
    custom_field = str(params.get("CustomField") or params.get("call_id") or "").strip() or None
    raw_status = str(params.get("Status") or params.get("CallStatus") or params.get("status") or "completed")
    recording_url = str(params.get("RecordingUrl") or params.get("recording_url") or "").strip() or None

    raw_duration = params.get("ConversationDuration") or params.get("Duration") or params.get("DialCallDuration")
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
        provider="exotel",
        call_sid=call_sid,
        call_id=custom_field,
        mapped_status=mapped_status,
        duration_sec=duration_sec,
        recording_url=recording_url,
        end_reason=raw_status,
    )
    return {
        "ok": True,
        "call_id": call.id if call else custom_field,
        "status": mapped_status.value,
    }


async def dial_exotel_outbound(
    *,
    call_id: str,
    to_number: str,
    from_number: str,
    record: bool = True,
    contact_id: str | None = None,
    db: AsyncSession | None = None,
    redis: Redis | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> str:
    """
    Initiate an outbound call through Exotel's ``/v1/Accounts/{sid}/Calls/connect.json`` API.

    * Enforces ``EXOTEL_CPS`` via ``SlidingWindowRateLimiter`` in Redis.
    * Enforces ``EXOTEL_MAX_CONCURRENT_CALLS`` global ceiling in Redis.
    * Resolves contact-specific ExoPhone ``virtual_number`` / ``caller_id`` from
      ``exotel_contacts`` when available.
    * Returns the Exotel ``CallSid``.
    """
    if not settings.EXOTEL_ACCOUNT_SID or not settings.EXOTEL_API_KEY or not settings.EXOTEL_API_TOKEN:
        raise AppError(
            "Exotel credentials (EXOTEL_ACCOUNT_SID, EXOTEL_API_KEY, EXOTEL_API_TOKEN) are not configured",
            status_code=503,
            code="EXOTEL_NOT_CONFIGURED",
        )

    # 1. Enforce Exotel CPS rate limit & global concurrency cap if Redis is provided
    if redis is not None:
        limiter = SlidingWindowRateLimiter(redis)
        cps_result = await limiter.hit(
            global_key("cps", "exotel"),
            limit=settings.provider_cps("exotel"),
            window_seconds=1,
        )
        if not cps_result.allowed:
            raise AppError(
                f"Exotel CPS rate limit ({cps_result.limit}/s) reached; retry in {cps_result.retry_after_seconds}s",
                status_code=429,
                code="PROVIDER_CPS_LIMIT",
            )

        global_conc_key = global_key("concurrent_calls", "exotel")
        current_global = await redis.incr(global_conc_key)
        await redis.expire(global_conc_key, settings.CALL_SLOT_TTL_SECONDS)
        if current_global > settings.provider_max_concurrent_calls("exotel"):
            await redis.decr(global_conc_key)
            raise AppError(
                "Exotel global concurrent call ceiling reached on this instance",
                status_code=429,
                code="PROVIDER_CONCURRENCY_LIMIT",
            )

    # 2. Check minute quota reservation for outbound call if db and redis are provided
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
                    "Outbound Exotel call %s blocked: quota exhausted for org %s (status=%s)",
                    call_id, call_row.organization_id, lease_res.status,
                )
                await release_provider_call_slot(redis, "exotel")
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

    # 3. Check ExotelContact overrides for this contact if DB session is provided
    caller_id = normalize_indian_e164(from_number) or from_number
    call_flow_url = f"{settings.TWILIO_WEBHOOK_BASE_URL}/webhooks/exotel/passthru"
    if db is not None and contact_id:
        exo_contact = (
            await db.execute(
                select(ExotelContact)
                .where(ExotelContact.contact_id == contact_id)
                .order_by(ExotelContact.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if exo_contact is not None:
            if exo_contact.caller_id:
                caller_id = exo_contact.caller_id
            elif exo_contact.virtual_number:
                caller_id = exo_contact.virtual_number
            if exo_contact.call_flow_id:
                call_flow_url = (
                    f"http://my.exotel.com/{settings.EXOTEL_ACCOUNT_SID}/exoml/start_voice/{exo_contact.call_flow_id}"
                )

    target_number = normalize_indian_e164(to_number) or to_number
    status_callback_url = f"{settings.TWILIO_WEBHOOK_BASE_URL}/webhooks/exotel/status"
    url = f"https://{settings.EXOTEL_SUBDOMAIN}/v1/Accounts/{settings.EXOTEL_ACCOUNT_SID}/Calls/connect.json"

    form_data: dict[str, str] = {
        "From": target_number,
        "CallerId": caller_id,
        "Url": call_flow_url,
        "CallType": "trans",
        "Record": "true" if record else "false",
        "CustomField": call_id,
        "StatusCallback": status_callback_url,
        "StatusCallbackEvents[0]": "terminal",
        "StatusCallbackContentType": "application/json",
    }

    auth = (
        settings.EXOTEL_API_KEY.get_secret_value(),
        settings.EXOTEL_API_TOKEN.get_secret_value(),
    )

    try:
        if http_client is not None:
            response = await http_client.post(url, data=form_data, auth=auth, timeout=15.0)
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(url, data=form_data, auth=auth)
    except httpx.HTTPError as exc:
        if redis is not None:
            await release_provider_call_slot(redis, "exotel")
        raise AppError(f"Exotel API transport error: {exc}", status_code=502, code="EXOTEL_API_ERROR") from exc

    if response.status_code >= 400:
        if redis is not None:
            await release_provider_call_slot(redis, "exotel")
        detail = response.text[:300]
        raise AppError(
            f"Exotel outbound call failed (HTTP {response.status_code}): {detail}",
            status_code=502,
            code="EXOTEL_API_ERROR",
        )

    try:
        payload = response.json()
        sid = str((payload.get("Call") or {}).get("Sid") or payload.get("Sid") or "").strip()
    except ValueError as exc:
        if redis is not None:
            await release_provider_call_slot(redis, "exotel")
        raise AppError("Malformed JSON response from Exotel API", status_code=502, code="EXOTEL_API_ERROR") from exc

    if not sid:
        if redis is not None:
            await release_provider_call_slot(redis, "exotel")
        raise AppError("Exotel API response did not include a CallSid", status_code=502, code="EXOTEL_API_ERROR")

    return sid
