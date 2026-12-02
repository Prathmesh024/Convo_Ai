"""
FastAPI WebSocket Route for live telephony streams (/voice/ws/{call_id}).

Handles:
  1. WebSocket handshake with telephony carrier (Exotel / Twilio / Plivo)
  2. Loading Call and Agent configuration from database
  3. First-speaker greeting playback (if Agent has greeting configured)
  4. Bidirectional streaming between Exotel and VoicePipelineSession
  5. Call teardown: saving conversation turns to CallTranscript and triggering
     Celery post-call tasks (analyze_call, upload_recording_to_s3)
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.time import utcnow
from app.database import AsyncSessionLocal
from app.models.call import Call
from app.models.call_transcript import CallTranscript
from app.models.enums import CallDirection, CallEndReason, CallStatus
from app.redis_client import redis
from app.voice.pipeline import VoicePipelineSession
from app.voice.protocol import (
    base64_to_bytes,
    parse_telephony_event,
)

logger = logging.getLogger("vocai.voice.ws")

voice_ws_router = APIRouter(tags=["Voice WebSocket"])


async def run_quota_heartbeat(
    org_id: str,
    call_id: str,
    plan: Any,
    session: VoicePipelineSession,
    quota_service: Any,
    call_started_at: Any,
    interval_s: float = 30.0,
    lease_s: int = 60,
) -> None:
    """
    Heartbeat background task for live calls (Step 3B).
    - Calls extend(org_id, call_id, lease_s, grace_s) every ~30 seconds.
    - Exceptions inside the heartbeat never crash the call; logged and retried next tick.
    - If Redis is unreachable for 2 ticks in a row, fails OPEN for up to 60 more seconds,
      logs an error, then enters WRAP_UP.
    - Enforces plan.max_call_duration_sec: enters WRAP_UP with end_reason = 'max_duration'.
    - If extend returns GRACE or DENIED, enters WRAP_UP with end_reason = 'quota_exhausted'.
    """
    from app.services.quota_meter_service import LeaseStatus, compute_grace_s

    grace_s = compute_grace_s(plan) if plan else 1800
    max_duration_s = getattr(plan, "max_call_duration_sec", None)
    consecutive_redis_failures = 0
    fail_open_started_at: float | None = None

    try:
        while not session._closed and not session.in_wrap_up:
            await asyncio.sleep(interval_s)
            if session._closed or session.in_wrap_up:
                break

            # 1. Enforce plan.max_call_duration_sec
            now = utcnow()
            if max_duration_s and call_started_at:
                elapsed_s = max(0, int((now - call_started_at).total_seconds()))
                if elapsed_s >= max_duration_s:
                    logger.warning(
                        "Call %s reached plan max_call_duration_sec (%ds). Entering WRAP_UP.",
                        call_id,
                        max_duration_s,
                    )
                    session.trigger_wrap_up(reason=CallEndReason.MAX_DURATION)
                    break

            # 2. Call extend(org_id, call_id, lease_s, grace_s)
            try:
                extend_res = await quota_service.extend(
                    org_id=org_id,
                    call_id=call_id,
                    lease_s=lease_s,
                    grace_s=grace_s,
                )
                consecutive_redis_failures = 0
                fail_open_started_at = None

                if extend_res.status in (LeaseStatus.GRACE, LeaseStatus.DENIED):
                    logger.warning(
                        "Call %s quota limit hit on heartbeat (status=%s). Entering WRAP_UP.",
                        call_id,
                        extend_res.status,
                    )
                    session.trigger_wrap_up(reason=CallEndReason.QUOTA_EXHAUSTED)
                    break

            except Exception as exc:
                consecutive_redis_failures += 1
                logger.warning(
                    "Heartbeat error extending lease for call %s (consecutive failures: %d): %s",
                    call_id,
                    consecutive_redis_failures,
                    exc,
                )

                # Availability vs Revenue trade-off decision:
                # If Redis is unreachable for 2 consecutive ticks (~60s), we fail OPEN for up to
                # 60 more seconds. This ensures customer calls are not abruptly severed by temporary
                # Redis hiccups, network blips, or master failovers. However, to bound the SaaS
                # platform's financial exposure to unmetered call minutes, once the 60s fail-open
                # window elapses without Redis recovery, revenue protection takes precedence over
                # availability, and we initiate a polite WRAP_UP to gracefully end the call.
                if consecutive_redis_failures >= 2:
                    loop_now = asyncio.get_event_loop().time()
                    if fail_open_started_at is None:
                        fail_open_started_at = loop_now
                        logger.error(
                            "Redis unreachable for 2 consecutive ticks on call %s. "
                            "Failing OPEN for up to 60s before enforcing WRAP_UP.",
                            call_id,
                        )
                    elif (loop_now - fail_open_started_at) >= 60.0:
                        logger.error(
                            "Redis sustained outage exceeded 60s fail-open on call %s. Triggering WRAP_UP.",
                            call_id,
                        )
                        session.trigger_wrap_up(reason=CallEndReason.QUOTA_EXHAUSTED)
                        break
    except asyncio.CancelledError:
        pass


async def _save_call_transcript_and_status(
    call_id: str,
    messages: list[dict[str, str]],
    end_reason: str = "COMPLETED",
) -> None:
    """Save conversation turns into CallTranscript and finalize Call status."""
    turns: list[dict[str, Any]] = []
    lines: list[str] = []

    for msg in messages:
        role = msg.get("role", "")
        content = msg.get("content", "")
        if role in ("user", "assistant"):
            speaker = "caller" if role == "user" else "agent"
            turns.append({"speaker": speaker, "text": content})
            lines.append(f"{speaker.upper()}: {content}")

    raw_transcript = "\n".join(lines) if lines else None

    async with AsyncSessionLocal() as db:
        call = (
            await db.execute(
                select(Call)
                .options(selectinload(Call.transcript))
                .where(Call.id == call_id)
            )
        ).scalar_one_or_none()

        if call:
            now = utcnow()
            call.ended_at = now
            if call.started_at:
                call.duration_sec = max(0, int((now - call.started_at).total_seconds()))
            call.status = CallStatus.COMPLETED
            if call.end_reason != CallEndReason.QUOTA_EXHAUSTED or end_reason == CallEndReason.QUOTA_EXHAUSTED:
                call.end_reason = end_reason

            if call.transcript is None and raw_transcript:
                tr = CallTranscript(
                    call_id=call.id,
                    raw_transcript=raw_transcript,
                    turns=turns,
                )
                db.add(tr)
            elif call.transcript is not None and raw_transcript:
                call.transcript.raw_transcript = raw_transcript
                call.transcript.turns = turns

            await db.commit()
            logger.info("Saved transcript and marked call %s as completed (end_reason=%s)", call_id, call.end_reason)

            # Trigger background Celery post-call tasks
            try:
                from app.tasks.post_call_tasks import analyze_call, upload_recording_to_s3
                analyze_call.delay(call_id)
                upload_recording_to_s3.delay(call_id)
            except Exception as exc:
                logger.debug("Could not queue Celery post-call tasks: %s", exc)


@voice_ws_router.websocket("/voice/ws/{call_id}")
async def handle_voice_websocket(websocket: WebSocket, call_id: str) -> None:
    """
    Bidirectional WebSocket endpoint for live phone calls.
    Exotel/Twilio streams caller audio in; we stream synthesized AI audio out.
    """
    await websocket.accept()
    logger.info("WebSocket connected for call_id=%s", call_id)

    # 1. Load Call and Agent config from DB
    agent_prompt = "You are a polite, helpful AI voice assistant."
    agent_greeting: str | None = None
    voice_id: str | None = None
    org_id: str | None = None
    call_direction: CallDirection = CallDirection.INBOUND
    call_started_at = None
    plan: Any = None
    quota_service: Any = None

    async with AsyncSessionLocal() as db:
        call_row = (
            await db.execute(
                select(Call)
                .options(selectinload(Call.agent))
                .where(Call.id == call_id)
            )
        ).scalar_one_or_none()

        if call_row:
            org_id = call_row.organization_id
            call_direction = call_row.direction
            if call_row.started_at is None:
                call_row.started_at = utcnow()
            call_started_at = call_row.started_at

            if call_row.status == CallStatus.QUEUED:
                call_row.status = CallStatus.IN_PROGRESS
                await db.commit()

            if call_row.agent:
                agent = call_row.agent
                from app.voice.language import build_multilingual_system_prompt

                agent_name = agent.name or "Assistant"
                agent_tone = agent.tone or "helpful and conversational"
                agent_lang = agent.language or "auto"
                agent_prompt = build_multilingual_system_prompt(
                    agent_name=agent_name,
                    base_prompt=agent.system_prompt or "",
                    tone=agent_tone,
                    language=agent_lang,
                )
                if agent.greeting:
                    agent_greeting = agent.greeting
                if agent.voice_id:
                    voice_id = agent.voice_id

            # 2. Check Plan minute quota before allowing call to proceed
            from app.models.subscription import Subscription
            from app.services.quota_meter_service import (
                LeaseStatus,
                QuotaMeterService,
                finalize_call_usage,
            )

            plan = None
            sub_res = await db.execute(
                select(Subscription)
                .options(selectinload(Subscription.plan))
                .where(Subscription.organization_id == org_id)
            )
            sub = sub_res.scalar_one_or_none()
            if sub and sub.plan:
                plan = sub.plan

            quota_service = QuotaMeterService(redis)
            allowed, lease_res = await quota_service.reserve_for_new_call(
                org_id=org_id,
                call_id=call_id,
                plan=plan,
                db=db,
            )

            if not allowed:
                logger.warning(
                    "Call %s rejected at start: minute quota exhausted for org %s (status=%s)",
                    call_id, org_id, lease_res.status,
                )
                call_row.end_reason = "quota_exhausted"
                call_row.status = (
                    CallStatus.FAILED if call_direction == CallDirection.OUTBOUND else CallStatus.COMPLETED
                )
                call_row.ended_at = utcnow()
                call_row.duration_sec = 0
                await db.commit()

                # For inbound calls: play short service unavailable message, then disconnect
                if call_direction == CallDirection.INBOUND:
                    try:
                        from app.voice.tts import TTSService
                        from app.voice.protocol import pcm16_to_mulaw, bytes_to_base64, build_media_message
                        tts = TTSService()
                        notice_text = "We are sorry, this service is currently unavailable. Please try again later."
                        pcm_audio = await tts.synthesize(notice_text, voice_id=voice_id)
                        if pcm_audio:
                            mulaw_bytes = pcm16_to_mulaw(pcm_audio)
                            b64_audio = bytes_to_base64(mulaw_bytes)
                            await websocket.send_text(
                                json.dumps(build_media_message("quota_blocked", b64_audio))
                            )
                            import asyncio
                            await asyncio.sleep(1.5)
                    except Exception as exc:
                        logger.debug("Could not play quota unavailable notice on call %s: %s", call_id, exc)

                await finalize_call_usage(call_id, org_id, 0, source="quota_blocked", redis_client=redis)
                await websocket.close()
                return

    # 3. Setup bidirectional sender callback
    async def send_to_telephony(frame: dict[str, Any]) -> None:
        try:
            await websocket.send_text(json.dumps(frame))
        except Exception:
            pass

    session: VoicePipelineSession | None = None
    stream_sid = ""

    try:
        # 4. Main event loop listening to telephony WebSocket frames
        while True:
            raw_text = await websocket.receive_text()
            event = parse_telephony_event(raw_text)

            if event.event_type == "start":
                stream_sid = event.stream_sid or (event.start_data.stream_sid if event.start_data else "")
                logger.info("Telephony stream started for call %s (streamSid=%s)", call_id, stream_sid)

                async def terminate_call_ws() -> None:
                    try:
                        await websocket.close()
                    except Exception:
                        pass

                # Initialize pipeline session
                session = VoicePipelineSession(
                    call_id=call_id,
                    stream_sid=stream_sid,
                    send_to_telephony=send_to_telephony,
                    system_prompt=agent_prompt,
                    voice_id=voice_id,
                    on_call_terminate=terminate_call_ws,
                )
                await session.start()

                # Start background quota heartbeat task (Step 3B)
                if org_id and quota_service is not None:
                    session.heartbeat_task = asyncio.create_task(
                        run_quota_heartbeat(
                            org_id=org_id,
                            call_id=call_id,
                            plan=plan,
                            session=session,
                            quota_service=quota_service,
                            call_started_at=call_started_at or utcnow(),
                        ),
                        name=f"heartbeat_{call_id}",
                    )

                # If Agent has a greeting, play it as the first utterance
                if agent_greeting and session.tts_client:
                    greeting_text = agent_greeting.strip()
                    logger.info("Playing initial greeting on call %s: '%s'", call_id, greeting_text)
                    session.messages.append({"role": "assistant", "content": greeting_text})
                    from app.voice.language import detect_language_for_tts
                    greeting_lang = detect_language_for_tts(greeting_text)
                    await session.tts_client.stream_text(
                        greeting_text,
                        context_id="greeting",
                        is_final=True,
                        language=greeting_lang,
                    )

            elif event.event_type == "media":
                if session and event.media_data:
                    # Decode base64 8kHz mu-law audio chunk from phone
                    mulaw_bytes = base64_to_bytes(event.media_data.payload_b64)
                    await session.handle_caller_audio(mulaw_bytes)

            elif event.event_type == "stop":
                logger.info("Telephony stream stopped for call %s", call_id)
                break

    except WebSocketDisconnect:
        logger.info("Telephony WebSocket disconnected for call %s", call_id)
    except Exception as exc:
        logger.warning("Error in voice WebSocket session for call %s: %s", call_id, exc)
    finally:
        # 5. Teardown and post-call save
        # Cancel and await heartbeat task on every end path
        if session and session.heartbeat_task and not session.heartbeat_task.done():
            session.heartbeat_task.cancel()
            try:
                await session.heartbeat_task
            except (asyncio.CancelledError, Exception):
                pass

        messages_to_save: list[dict[str, str]] = []
        wrap_up_reason: str | None = None
        if session:
            messages_to_save = list(session.messages)
            wrap_up_reason = session.wrap_up_reason
            await session.close()

        final_end_reason = wrap_up_reason or "completed"
        await _save_call_transcript_and_status(call_id, messages_to_save, end_reason=final_end_reason)

        # 6. Finalize minute quota lease & settle in Redis
        now = utcnow()
        measured_sec = max(0, int((now - call_started_at).total_seconds())) if call_started_at else 0
        if org_id:
            from app.services.quota_meter_service import finalize_call_usage
            await finalize_call_usage(call_id, org_id, measured_sec, source="ws_disconnect", redis_client=redis)

        # Release concurrency slot in Redis
        if org_id and redis:
            try:
                await redis.decr(f"concurrent_calls:{org_id}")
                await redis.hdel(f"org:{org_id}:live_calls", call_id)
            except Exception:
                pass

