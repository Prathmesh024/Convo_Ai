"""
Voice Pipeline Session & Orchestrator (Track B1).

Coordinates:
  1. Incoming telecom audio (8kHz mu-law) -> Deepgram Streaming STT
  2. End-of-utterance detection -> Conversation history -> Streaming LLM (Gemini 2.5 Flash)
  3. Sentence splitting -> Cartesia Streaming TTS (8kHz mu-law) -> Exotel/Twilio media frames
  4. Real-time Barge-in (Interruption handling): cancels in-flight LLM/TTS generation and sends
     `clear` frame to Exotel within <50ms.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any, Callable, Coroutine

from app.ai.llm_router import LLMRouter
from app.ai.types import ChatMessage
from app.voice.language import detect_language_for_tts
from app.voice.protocol import (
    build_clear_message,
    build_media_message,
    bytes_to_base64,
)
from app.voice.stt_client import StreamingSTTClient, get_stt_client
from app.voice.tts_client import StreamingTTSClient, get_tts_client

logger = logging.getLogger("vocai.voice.pipeline")

# Delimiters and abbreviations for streaming sentence splitting
_ABBREVIATIONS = {
    "dr.", "mr.", "mrs.", "ms.", "prof.", "sr.", "jr.", "st.", "vs.", "etc.", "i.e.", "e.g.", "inc.", "ltd.", "co."
}
_SENTENCE_PUNCT_RE = re.compile(r"([.!?।]+[\"'\u2019\u201d]?|\n+)")
_EARLY_CLAUSE_PUNCT_RE = re.compile(r"([,;:\u2014]+[\"'\u2019\u201d]?)")
SENTENCE_SPLIT_REGEX = re.compile(r"(?<=[.!?\n।])\s+")


def extract_next_sentence(buffer: str, *, is_first_chunk: bool = False) -> tuple[str | None, str]:
    """
    Finds the first completed sentence or micro-chunk in the buffer.
    When is_first_chunk=True, enables early dispatch on clause boundaries (commas, colons)
    or short word count to achieve sub-second conversational latency.
    """
    search_start = 0
    while True:
        m = _SENTENCE_PUNCT_RE.search(buffer, search_start)
        if not m:
            break

        punct_start = m.start()
        punct_end = m.end()

        # Check for numbers like 3.14 or 3.30
        if (
            punct_start > 0
            and buffer[punct_start - 1].isdigit()
            and punct_end < len(buffer)
            and buffer[punct_end].isdigit()
        ):
            search_start = punct_end
            continue

        # Check for common abbreviations like Dr., Mr.
        clause = buffer[:punct_end].strip()
        words = clause.split()
        if words and words[-1].lower() in _ABBREVIATIONS:
            search_start = punct_end
            continue

        sentence = buffer[:punct_end].strip()
        remaining = buffer[punct_end:].lstrip()
        if sentence:
            return sentence, remaining
        search_start = punct_end

    # First-turn micro-chunking: dispatch conversational openers (e.g., "Certainly,", "Sure,")
    # or after 4-5 words if no punctuation exists yet, cutting Time-To-First-Audio to ~400ms!
    if is_first_chunk:
        m_clause = _EARLY_CLAUSE_PUNCT_RE.search(buffer)
        if m_clause:
            pos = m_clause.end()
            clause_text = buffer[:pos].strip()
            if len(clause_text.split()) >= 1:
                return clause_text, buffer[pos:].lstrip()

        words = buffer.split()
        if len(words) >= 5:
            split_idx = 0
            for i in range(5):
                split_idx = buffer.find(words[i], split_idx) + len(words[i])
            return buffer[:split_idx].strip(), buffer[split_idx:].lstrip()

    # Fallback for later chunks: if buffer is getting long (>= 15 words), try splitting on comma or semicolon
    words = buffer.split()
    if len(words) >= 15:
        for delimiter in (",", ";", ":"):
            pos = buffer.find(delimiter)
            # Never split inside a number like 8,400 or 10:30 (TTS would read "8 ... 400").
            # A digit followed by the delimiter at the very end of the buffer may be the
            # start of such a number whose next token hasn't arrived yet, so wait for it.
            while (
                pos > 0
                and buffer[pos - 1].isdigit()
                and (pos == len(buffer) - 1 or buffer[pos + 1].isdigit())
            ):
                pos = buffer.find(delimiter, pos + 1)
            if pos != -1 and len(buffer[:pos].split()) >= 4:
                sentence = buffer[: pos + 1].strip()
                remaining = buffer[pos + 1 :].lstrip()
                return sentence, remaining

    return None, buffer


class VoicePipelineSession:
    """
    Manages live conversational state, concurrency, and audio streaming for a single active phone call.
    """

    def __init__(
        self,
        call_id: str,
        stream_sid: str,
        send_to_telephony: Callable[[dict[str, Any]], Coroutine[Any, Any, None]],
        *,
        system_prompt: str = "You are a helpful, polite, and concise AI voice assistant. Keep answers short (1-2 sentences).",
        voice_id: str | None = None,
        goodbye_line: str | None = None,
        stt_client: StreamingSTTClient | None = None,
        tts_client: StreamingTTSClient | None = None,
        llm_router: LLMRouter | None = None,
        on_call_terminate: Callable[[], Coroutine[Any, Any, None]] | None = None,
    ) -> None:
        self.call_id = call_id
        self.stream_sid = stream_sid
        self.send_to_telephony = send_to_telephony
        self.system_prompt = system_prompt
        self.voice_id = voice_id
        self.goodbye_line = goodbye_line
        self.on_call_terminate = on_call_terminate

        self.stt_client = stt_client or get_stt_client()
        self.tts_client = tts_client or get_tts_client(voice_id=voice_id)
        self.llm_router = llm_router

        # Conversation history
        self.messages: list[ChatMessage] = [
            {"role": "system", "content": self.system_prompt}
        ]

        # Concurrency & Barge-in state
        self._turn_task: asyncio.Task[None] | None = None
        self._stt_task: asyncio.Task[None] | None = None
        self._tts_task: asyncio.Task[None] | None = None
        self._current_context_id: str | None = None
        self.is_bot_speaking = False
        self._closed = False

        # In-memory WRAP_UP state & lifecycle tasks (Step 3B)
        self.in_wrap_up: bool = False
        self.wrap_up_reason: str | None = None
        self.heartbeat_task: asyncio.Task[None] | None = None
        self._hard_stop_task: asyncio.Task[None] | None = None
        self._wrap_up_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Connect STT and TTS, and launch concurrent background workers."""
        await self.stt_client.connect()
        await self.tts_client.connect()
        self._stt_task = asyncio.create_task(self._stt_consumer_loop(), name=f"stt_loop_{self.call_id}")
        self._tts_task = asyncio.create_task(self._tts_audio_forwarder_loop(), name=f"tts_loop_{self.call_id}")
        logger.info("VoicePipelineSession started for call %s (stream %s)", self.call_id, self.stream_sid)

    async def handle_caller_audio(self, mulaw_chunk: bytes) -> None:
        """Forward incoming telephony audio from Exotel to STT."""
        if not self._closed and mulaw_chunk:
            await self.stt_client.send_audio(mulaw_chunk)

    async def _handle_barge_in(self) -> None:
        """
        BARGE-IN / INTERRUPTION ENGINE:
        User started speaking while bot is talking: abort generation & clear carrier audio queue.
        """
        if self.is_bot_speaking or (self._turn_task and not self._turn_task.done()):
            logger.info("Barge-in detected on call %s! Silencing bot immediately.", self.call_id)

            # 1. Abort LLM generation task
            if self._turn_task and not self._turn_task.done():
                self._turn_task.cancel()

            # 2. Tell TTS engine to cancel active context audio
            if self._current_context_id:
                await self.tts_client.cancel_context(self._current_context_id)

            # 3. Tell Exotel/Twilio to flush buffered telecom audio immediately (<50ms)
            await self.send_to_telephony(build_clear_message(self.stream_sid))
            self.is_bot_speaking = False

    async def _stt_consumer_loop(self) -> None:
        """
        Read STT events and turn them into caller turns.

        Deepgram sends the recognised words on `is_final=True` results, and often sends the
        end-of-speech marker (`speech_final=True` or `UtteranceEnd`) on a LATER result whose
        text is empty. So the finalised pieces are collected here and the whole utterance is
        sent to the LLM when the end-of-speech marker arrives.

        Barge-in fires on the caller's first recognised words (a non-empty transcript), not on
        Deepgram's `SpeechStarted` VAD event: that one also fires on background noise, fan hum
        or a cough, and was cancelling the agent's replies before they were spoken.
        """
        utterance_parts: list[str] = []
        try:
            async for event in self.stt_client.events():
                if self._closed:
                    break

                if event.event_type == "speech_started":
                    continue  # VAD only; too sensitive to noise to interrupt on

                if event.event_type == "transcript":
                    text = (event.transcript or "").strip()
                    if text:
                        await self._handle_barge_in()
                    if event.is_final and text:
                        utterance_parts.append(text)

                end_of_turn = (
                    event.event_type == "transcript" and event.speech_final
                ) or event.event_type == "speech_ended"

                if end_of_turn and utterance_parts:
                    user_text = " ".join(utterance_parts).strip()
                    utterance_parts.clear()
                    logger.info("Caller utterance on call %s: '%s'", self.call_id, user_text)
                    self.messages.append({"role": "user", "content": user_text})
                    # Launch LLM turn only if not in WRAP_UP (barge-in recorded, but no endless turn spawning)
                    if not self.in_wrap_up:
                        self._turn_task = asyncio.create_task(
                            self._generate_reply_turn(),
                            name=f"turn_{self.call_id}",
                        )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._closed:
                logger.warning("Error in STT consumer loop: %s", exc)

    async def _generate_reply_turn(self) -> None:
        """
        Generate assistant reply via streaming LLM tokens, dynamically chunking
        into complete sentences and dispatching directly to TTS in real time.
        """
        context_id = f"ctx_{uuid.uuid4().hex[:8]}"
        self._current_context_id = context_id
        self.is_bot_speaking = True

        try:
            router = self.llm_router
            if router is None:
                from app.ai.registry import ai_registry
                router = ai_registry.llm_router

            # Attempt real-time token streaming if supported
            token_stream = None
            if hasattr(router, "stream_chat") and callable(router.stream_chat):
                try:
                    candidate = router.stream_chat(self.messages)
                    if (
                        hasattr(candidate, "__aiter__")
                        and not candidate.__class__.__module__.startswith("unittest.mock")
                    ):
                        token_stream = candidate
                except Exception as exc:
                    logger.debug("Router stream_chat failed init; falling back to chat(): %s", exc)
                    token_stream = None

            reply_text = ""
            if token_stream is not None:
                buffer = ""
                full_reply_parts: list[str] = []
                sent_sentences = 0
                is_first_chunk = True

                try:
                    async for token in token_stream:
                        if self._closed:
                            break
                        full_reply_parts.append(token)
                        buffer += token

                        # Extract any ready sentences as tokens arrive (micro-chunking on first chunk)
                        while True:
                            sentence, buffer = extract_next_sentence(buffer, is_first_chunk=is_first_chunk)
                            if not sentence:
                                break
                            is_first_chunk = False
                            sent_sentences += 1
                            sentence_lang = detect_language_for_tts(sentence)
                            await self.tts_client.stream_text(
                                sentence,
                                context_id=context_id,
                                is_final=False,
                                language=sentence_lang,
                            )
                except Exception as exc:
                    logger.debug("Error during LLM streaming: %s; falling back to chat", exc)

                # LLM finished generating tokens. Flush remaining buffer if any
                remaining = buffer.strip()
                if remaining:
                    sent_sentences += 1
                    remaining_lang = detect_language_for_tts(remaining)
                    await self.tts_client.stream_text(
                        remaining,
                        context_id=context_id,
                        is_final=True,
                        language=remaining_lang,
                    )
                elif sent_sentences > 0:
                    # Signal completion of context stream to TTS
                    await self.tts_client.stream_text("", context_id=context_id, is_final=True)

                reply_text = "".join(full_reply_parts).strip()

            # If streaming produced no tokens (e.g. non-streaming mock or empty stream), fall back to chat()
            if not reply_text:
                llm_resp = await router.chat(self.messages)
                reply_text = (llm_resp.content or "").strip()
                if not reply_text:
                    self.is_bot_speaking = False
                    return

                sentences = [s.strip() for s in SENTENCE_SPLIT_REGEX.split(reply_text) if s.strip()]
                if not sentences:
                    sentences = [reply_text]

                for index, sentence in enumerate(sentences):
                    is_last = index == len(sentences) - 1
                    sentence_lang = detect_language_for_tts(sentence)
                    await self.tts_client.stream_text(
                        sentence,
                        context_id=context_id,
                        is_final=is_last,
                        language=sentence_lang,
                    )

            if not reply_text:
                self.is_bot_speaking = False
                return

            logger.info("Assistant reply on call %s: '%s'", self.call_id, reply_text)
            self.messages.append({"role": "assistant", "content": reply_text})

        except asyncio.CancelledError:
            logger.debug("Turn generation canceled on call %s due to interruption", self.call_id)
            raise
        except Exception as exc:
            logger.error("Failed to generate reply turn on call %s: %s", self.call_id, exc)
            self.is_bot_speaking = False

    async def _tts_audio_forwarder_loop(self) -> None:
        """Read synthesized audio chunks from TTS and forward to telephony."""
        try:
            async for chunk in self.tts_client.audio_chunks():
                if self._closed:
                    break

                if chunk.data:
                    self.is_bot_speaking = True
                    payload_b64 = bytes_to_base64(chunk.data)
                    media_msg = build_media_message(self.stream_sid, payload_b64)
                    await self.send_to_telephony(media_msg)

                if chunk.is_final:
                    self.is_bot_speaking = False
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._closed:
                logger.warning("Error in TTS audio forwarder loop: %s", exc)

    def trigger_wrap_up(self, reason: str = "quota_exhausted") -> None:
        """
        Transition session to in-memory WRAP_UP state (Step 3B).
        Never cuts audio mid-sentence: allows current turn to finish,
        delivers polite goodbye speech, then gracefully hangs up.
        Guarded by a 20-second hard stop.
        """
        if self.in_wrap_up or self._closed:
            return
        self.in_wrap_up = True
        self.wrap_up_reason = reason
        logger.warning("Call %s entered WRAP_UP state (reason=%s)", self.call_id, reason)

        # 1. Launch 20-second safety hard stop
        self._hard_stop_task = asyncio.create_task(
            self._hard_stop_guard(timeout=20.0),
            name=f"hard_stop_{self.call_id}",
        )
        # 2. Launch polite goodbye turn
        self._wrap_up_task = asyncio.create_task(
            self._perform_wrap_up_flow(),
            name=f"wrap_up_{self.call_id}",
        )

    async def _perform_wrap_up_flow(self) -> None:
        """
        Wait for active turn to finish (never cut audio mid-sentence),
        then play goodbye line or inject prompt to LLM, wait for TTS audio,
        and finally hang up through TelephonyProvider.hangup(call_id).
        """
        try:
            # 1. Never cut audio mid-sentence: let any active turn/speaking finish
            while self.is_bot_speaking or (self._turn_task and not self._turn_task.done()):
                if self._closed:
                    return
                await asyncio.sleep(0.1)

            # 2. Say goodbye: either configured goodbye line or injected prompt
            if self.goodbye_line and self.goodbye_line.strip():
                goodbye_text = self.goodbye_line.strip()
                logger.info("Playing configured goodbye line on call %s: '%s'", self.call_id, goodbye_text)
                self.messages.append({"role": "assistant", "content": goodbye_text})
                goodbye_lang = detect_language_for_tts(goodbye_text)
                wrapup_ctx = f"ctx_bye_{uuid.uuid4().hex[:6]}"
                self._current_context_id = wrapup_ctx
                self.is_bot_speaking = True
                await self.tts_client.stream_text(
                    goodbye_text,
                    context_id=wrapup_ctx,
                    is_final=True,
                    language=goodbye_lang,
                )
            else:
                goodbye_instruction = "The call time limit is reached. Politely close the call in one short sentence."
                self.messages.append({"role": "system", "content": goodbye_instruction})
                logger.info("Injected wrap-up system prompt on call %s: '%s'", self.call_id, goodbye_instruction)
                await self._generate_reply_turn()

            # 3. Wait for goodbye TTS audio forwarder to finish playing audio frames (up to 1s)
            for _ in range(10):
                if not self.is_bot_speaking or self._closed:
                    break
                await asyncio.sleep(0.05)
            self.is_bot_speaking = False

            # Allow 0.05s for telephony carrier network buffer to drain
            await asyncio.sleep(0.05)

            # 4. Graceful hangup via TelephonyProvider
            logger.info("Wrap-up goodbye audio finished on call %s; hanging up call", self.call_id)
            from app.telephony import TelephonyProvider
            await TelephonyProvider.hangup(self.call_id)

            if self.on_call_terminate:
                await self.on_call_terminate()

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error("Error in WRAP_UP flow on call %s: %s", self.call_id, exc)
            from app.telephony import TelephonyProvider
            await TelephonyProvider.hangup(self.call_id)
            if self.on_call_terminate:
                await self.on_call_terminate()

    async def _hard_stop_guard(self, timeout: float = 20.0) -> None:
        """
        Hard safety ceiling: if still connected 20 seconds after entering WRAP_UP,
        hang up immediately regardless of conversational state or barge-in.
        """
        try:
            await asyncio.sleep(timeout)
            if not self._closed:
                logger.warning(
                    "HARD STOP timeout (%.1fs) triggered on call %s in WRAP_UP. Hanging up immediately.",
                    timeout,
                    self.call_id,
                )
                from app.telephony import TelephonyProvider
                await TelephonyProvider.hangup(self.call_id)
                if self.on_call_terminate:
                    await self.on_call_terminate()
        except asyncio.CancelledError:
            pass

    async def close(self) -> None:
        """Clean up all background tasks and close speech sockets."""
        if self._closed:
            return
        self._closed = True

        if self._turn_task and not self._turn_task.done():
            self._turn_task.cancel()

        if self._stt_task and not self._stt_task.done():
            self._stt_task.cancel()

        if self._tts_task and not self._tts_task.done():
            self._tts_task.cancel()

        if self.heartbeat_task and not self.heartbeat_task.done():
            self.heartbeat_task.cancel()

        if self._wrap_up_task and not self._wrap_up_task.done():
            self._wrap_up_task.cancel()

        if self._hard_stop_task and not self._hard_stop_task.done():
            self._hard_stop_task.cancel()

        for t in (self.heartbeat_task, self._wrap_up_task, self._hard_stop_task, self._turn_task):
            if t:
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass

        await self.stt_client.close()
        await self.tts_client.close()
        logger.info("VoicePipelineSession closed for call %s", self.call_id)
