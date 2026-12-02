"""WebSocket Router for Exotel and Real-time Voice Calls.

Mounts:
    WS /voice/ws/{call_id}

Pipeline per turn:
1. Exotel sends μ-law media frames.
2. Decode to 16-bit linear PCM (audio_utils.py).
3. Transcribe speech using STT (stt.py - Deepgram Nova-3 / Groq Whisper).
4. Inject Knowledge Base RAG chunks and history (prompt_builder.py).
5. Generate conversational response via LLMRouter (Gemini / Groq).
6. Synthesize voice audio (tts.py - Cartesia / ElevenLabs).
7. Encode to μ-law Base64 and stream back to Exotel.
"""

import json
import logging
from typing import Optional
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.registry import ai_registry
from app.config import get_settings
from app.database import get_db
from app.redis_client import get_redis
from app.voice.audio_utils import (
    decode_b64_ulaw_to_pcm16,
    encode_pcm16_to_b64_ulaw,
    build_exotel_media_event,
    build_exotel_clear_event,
    build_exotel_mark_event,
)
from app.voice.prompt_builder import build_voice_messages
from app.voice.session import CallSession, SessionManager
from app.voice.stt import STTService
from app.voice.tts import TTSService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/voice", tags=["Voice Pipeline"])


@router.websocket("/ws/{call_id}")
async def voice_websocket_endpoint(
    websocket: WebSocket,
    call_id: str,
    agent_id: str = Query("default_agent"),
    org_id: str = Query("default_org"),
    system_prompt: Optional[str] = Query(None),
) -> None:
    """Real-time bidirectional audio stream for Exotel telephony."""
    await websocket.accept()

    settings = get_settings()
    redis = get_redis()
    stt_service = STTService()
    tts_service = TTSService()

    # Check concurrent call quota
    slot_acquired = await SessionManager.acquire_slot(
        redis=redis,
        org_id=org_id,
        call_id=call_id,
        max_concurrent=settings.INSTANCE_MAX_CONCURRENT_CALLS,
        ttl_seconds=settings.CALL_SLOT_TTL_SECONDS,
    )
    if not slot_acquired:
        logger.warning("Rejecting call %s: concurrent limit reached for org %s", call_id, org_id)
        await websocket.close(code=1008, reason="Concurrent call quota exceeded")
        return

    session = CallSession(
        call_id=call_id,
        org_id=org_id,
        agent_id=agent_id,
        system_prompt=system_prompt or "You are a professional, helpful voice assistant for Vocai.",
    )

    audio_buffer = bytearray()
    stream_sid: Optional[str] = None

    try:
        while True:
            raw_msg = await websocket.receive_text()
            try:
                data = json.loads(raw_msg)
            except Exception:
                continue

            event = data.get("event")

            # 1. Telephony Handshake Events
            if event == "connected":
                logger.info("Exotel connected for call %s", call_id)
                continue

            elif event == "start":
                stream_sid = data.get("stream_sid")
                session.stream_sid = stream_sid
                logger.info("Stream started with stream_sid: %s for call %s", stream_sid, call_id)
                continue

            # 2. Inbound Caller Media Frame
            elif event == "media":
                payload = data.get("media", {}).get("payload", "")
                if payload:
                    pcm_chunk = decode_b64_ulaw_to_pcm16(payload)
                    audio_buffer.extend(pcm_chunk)
                continue

            # 3. Direct Turn Processing (Triggered upon silence, end-of-speech, or test event)
            elif event in ("turn_end", "user_text"):
                user_text = ""

                if event == "user_text":
                    # Direct test mode (skip audio decoding)
                    user_text = data.get("text", "").strip()
                elif audio_buffer:
                    # Transcribe buffered audio via STT
                    pcm_to_process = bytes(audio_buffer)
                    audio_buffer.clear()
                    user_text = await stt_service.transcribe(pcm_to_process)

                if not user_text:
                    continue

                logger.info("Call %s user transcript: '%s'", call_id, user_text)

                # Step A: Barge-in clear (interrupt any previous playback)
                if stream_sid:
                    await websocket.send_json(build_exotel_clear_event(stream_sid))

                # Step B: RAG + Prompt Construction
                llm_router = ai_registry.llm_router
                embedding_provider = ai_registry.embeddings

                # Get async DB session
                async for db_session in get_db():
                    messages = await build_voice_messages(
                        session=session,
                        user_query=user_text,
                        db=db_session,
                        embeddings=embedding_provider,
                        top_k=settings.RAG_TOP_K,
                    )
                    break

                # Record user query in session
                session.add_user_message(user_text)

                # Step C: Generate LLM response
                llm_resp = await llm_router.chat(
                    messages=messages,
                    max_tokens=settings.LLM_DEFAULT_MAX_TOKENS,
                    temperature=0.7,
                )
                assistant_text = (llm_resp.content or "").strip()
                if not assistant_text:
                    continue

                logger.info("Call %s assistant response: '%s'", call_id, assistant_text)
                session.add_assistant_message(assistant_text)

                # Step D: Synthesize Speech via TTS
                synthesized_pcm = await tts_service.synthesize(assistant_text)
                if synthesized_pcm and stream_sid:
                    # Chunk outbound audio into 20ms slices (160 samples = 320 bytes linear PCM at 8kHz)
                    chunk_size = 320
                    for offset in range(0, len(synthesized_pcm), chunk_size):
                        pcm_slice = synthesized_pcm[offset : offset + chunk_size]
                        b64_ulaw = encode_pcm16_to_b64_ulaw(pcm_slice)
                        await websocket.send_json(build_exotel_media_event(stream_sid, b64_ulaw))

                    # Send mark event when finished streaming response
                    await websocket.send_json(build_exotel_mark_event(stream_sid, f"turn_{len(session.history)}"))

                # In test mode, also return JSON with full turn details
                if event == "user_text":
                    await websocket.send_json({
                        "event": "bot_response",
                        "transcript": user_text,
                        "response": assistant_text,
                        "history_turns": len(session.history) // 2,
                    })

            elif event == "stop":
                logger.info("Exotel stream stopped for call %s", call_id)
                break

    except WebSocketDisconnect:
        logger.info("WebSocket disconnected for call %s", call_id)
    except Exception as exc:
        logger.exception("Error in voice stream for call %s: %s", call_id, exc)
    finally:
        await SessionManager.release_slot(redis=redis, org_id=org_id, call_id=call_id)
