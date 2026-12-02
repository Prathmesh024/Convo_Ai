"""
Streaming Text-to-Speech (TTS) Client for real-time live calls.

Primary Provider: Cartesia Sonic-2 over persistent WebSocket (wss://api.cartesia.ai/tts/websocket).
Supports:
  - Sub-100ms Time-to-First-Byte (TTFB) audio chunk streaming
  - Native 8kHz ITU-T G.711 mu-law output (container="raw", encoding="pcm_mulaw", sample_rate=8000)
    which directly streams to Exotel/Twilio without transcoding
  - Mid-stream cancellation on user interruption (Barge-in: {"context_id": ..., "cancel": true})
  - Pluggable TTS provider registry (Cartesia, Smallest.ai, Mock for offline testing)
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

import httpx
import websockets

from app.config import settings
from app.voice.protocol import pcm16_to_mulaw

logger = logging.getLogger("vocai.voice.tts")


@dataclass
class TTSAudioChunk:
    data: bytes  # Raw 8kHz mu-law audio (telephony ready)
    context_id: str
    is_final: bool = False  # True when generation for this context_id is complete


@runtime_checkable
class StreamingTTSClient(Protocol):
    """Interface for any streaming TTS provider (Cartesia, Smallest.ai, ElevenLabs WebSocket)."""

    async def connect(self) -> None:
        """Establish persistent WebSocket connection to the speech engine."""
        ...

    async def stream_text(
        self,
        text: str,
        context_id: str,
        is_final: bool = True,
        *,
        language: str | None = None,
    ) -> None:
        """Push a text chunk/sentence to the engine with optional dynamic language tag."""
        ...

    async def cancel_context(self, context_id: str) -> None:
        """Instantly cancel generation for context_id upon caller interruption."""
        ...

    async def audio_chunks(self) -> AsyncIterator[TTSAudioChunk]:
        """Yield synthesized raw audio chunks as they arrive from the WebSocket."""
        ...

    async def close(self) -> None:
        """Gracefully close the speech stream."""
        ...


class CartesiaStreamingTTS:
    """
    Production-grade streaming TTS client for Cartesia Sonic-2 / Sonic-Multilingual.
    Streams 8kHz mu-law audio directly over persistent WebSocket.
    """

    DEFAULT_API_VERSION = "2024-06-10"

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model_id: str = "sonic-2",
        voice_id: str | None = None,
        sample_rate: int = 8000,
        encoding: str = "pcm_mulaw",
        api_version: str = DEFAULT_API_VERSION,
        language: str | None = None,
    ) -> None:
        self.api_key = api_key or (settings.CARTESIA_API_KEY.get_secret_value() if settings.CARTESIA_API_KEY else "")
        self.model_id = model_id
        self.voice_id = voice_id or settings.CARTESIA_VOICE_ID or ""
        self.sample_rate = sample_rate
        self.encoding = encoding
        self.api_version = api_version
        self.language = language

        self._ws: Any = None
        self._receive_task: asyncio.Task[None] | None = None
        self._audio_queue: asyncio.Queue[TTSAudioChunk | None] = asyncio.Queue()
        self._active_contexts: set[str] = set()
        self._closed = False

    def build_ws_url(self) -> str:
        """Construct the Cartesia streaming WebSocket URL."""
        return (
            f"wss://api.cartesia.ai/tts/websocket"
            f"?api_key={self.api_key}&cartesia_version={self.api_version}"
        )

    async def connect(self) -> None:
        """Connect to Cartesia WebSocket and spawn background audio reader."""
        if not self.api_key:
            raise ValueError("CARTESIA_API_KEY is not configured")

        url = self.build_ws_url()
        try:
            self._ws = await websockets.connect(url, open_timeout=10.0)
            self._closed = False
            self._audio_queue = asyncio.Queue()
            self._receive_task = asyncio.create_task(self._reader_loop(), name="cartesia_tts_reader")
            logger.info("Connected to Cartesia TTS WebSocket (model=%s, voice=%s)", self.model_id, self.voice_id)
        except Exception as exc:
            logger.error("Failed to connect to Cartesia TTS WebSocket: %s", exc)
            raise

    def build_payload(
        self,
        text: str,
        context_id: str,
        is_final: bool = True,
        *,
        language: str | None = None,
    ) -> dict[str, Any]:
        """Construct the Cartesia synthesis frame payload with dynamic language targeting."""
        clean_text = text.strip()
        target_lang = language or self.language
        if not target_lang or target_lang in ("multi", "auto"):
            if any("\u0900" <= char <= "\u097F" for char in clean_text):
                target_lang = "hi"
            else:
                target_lang = "en"

        payload: dict[str, Any] = {
            "context_id": context_id,
            "model_id": self.model_id,
            "transcript": clean_text,
            "voice": {
                "mode": "id",
                "id": self.voice_id,
            },
            "output_format": {
                "container": "raw",
                "encoding": self.encoding,
                "sample_rate": self.sample_rate,
            },
            "continue": not is_final,
        }
        if target_lang:
            payload["language"] = target_lang
        return payload

    async def stream_text(
        self,
        text: str,
        context_id: str,
        is_final: bool = True,
        *,
        language: str | None = None,
    ) -> None:
        """
        Send a text sentence to Cartesia for immediate streaming audio synthesis.
        Dynamically passes target language tag (e.g. 'hi' or 'en') for authentic pronunciation.
        """
        clean_text = text.strip()
        if not clean_text:
            return

        if self._ws is None or self._closed:
            logger.warning("Attempted to stream text to closed Cartesia client")
            return

        self._active_contexts.add(context_id)
        payload = self.build_payload(clean_text, context_id, is_final=is_final, language=language)

        try:
            await self._ws.send(json.dumps(payload))
        except Exception as exc:
            logger.warning("Failed to send text to Cartesia: %s", exc)

    async def cancel_context(self, context_id: str) -> None:
        """
        BARGE-IN / INTERRUPTION:
        Instructs Cartesia to halt audio synthesis for this context_id immediately.
        """
        if context_id in self._active_contexts:
            self._active_contexts.discard(context_id)

        if self._ws is None or self._closed:
            return

        cancel_msg = {"context_id": context_id, "cancel": True}
        try:
            await self._ws.send(json.dumps(cancel_msg))
            logger.debug("Sent Cartesia cancellation for context %s", context_id)
        except Exception as exc:
            logger.debug("Failed to send cancel to Cartesia for context %s: %s", context_id, exc)

    async def _reader_loop(self) -> None:
        """Continuously receive JSON frames from Cartesia and enqueue decoded audio chunks."""
        try:
            async for raw_message in self._ws:
                if isinstance(raw_message, bytes):
                    raw_message = raw_message.decode("utf-8", errors="ignore")

                try:
                    data = json.loads(raw_message)
                except Exception:
                    continue

                ctx_id = str(data.get("context_id", ""))
                done = bool(data.get("done", False))
                audio_b64 = data.get("data")

                if done:
                    self._active_contexts.discard(ctx_id)

                audio_bytes = base64.b64decode(audio_b64) if audio_b64 else b""
                if audio_bytes or done:
                    chunk = TTSAudioChunk(
                        data=audio_bytes,
                        context_id=ctx_id,
                        is_final=done,
                    )
                    await self._audio_queue.put(chunk)

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._closed:
                logger.warning("Cartesia reader loop error: %s", exc)
        finally:
            await self._audio_queue.put(None)  # Sentinel to end stream

    async def audio_chunks(self) -> AsyncIterator[TTSAudioChunk]:
        """Yield synthesized raw audio chunks as they arrive from Cartesia."""
        while not self._closed:
            chunk = await self._audio_queue.get()
            if chunk is None:
                break
            yield chunk

    async def close(self) -> None:
        """Close Cartesia WebSocket connection and clean up."""
        if self._closed:
            return
        self._closed = True

        if self._ws:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

        if self._receive_task and not self._receive_task.done():
            self._receive_task.cancel()
            try:
                await self._receive_task
            except asyncio.CancelledError:
                pass


# ── 2. Sarvam AI Streaming TTS Client (Indian Languages) ────────────────────


class SarvamStreamingTTS:
    """
    Streaming Text-to-Speech client for Sarvam AI (Bulbul model).
    Specialized for Indian languages: Hindi (hi-IN), Marathi (mr-IN), and Indian English (en-IN).
    Outputs 8kHz ITU-T G.711 mu-law audio chunks directly streamed to Exotel/Twilio telephony.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model: str | None = None,
        speaker: str | None = None,
        voice_id: str | None = None,
        language_code: str | None = None,
        sample_rate: int = 8000,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.api_key = api_key or (
            settings.SARVAM_API_KEY.get_secret_value() if settings.SARVAM_API_KEY else ""
        )
        self.model = model or getattr(settings, "SARVAM_TTS_MODEL", "bulbul:v1")
        self.speaker = speaker or voice_id or getattr(settings, "SARVAM_DEFAULT_SPEAKER", "meera")
        self.language_code = language_code or getattr(settings, "SARVAM_DEFAULT_LANGUAGE", "hi-IN")
        self.sample_rate = sample_rate
        self._http_client = http_client
        self._owns_client = False
        self._audio_queue: asyncio.Queue[TTSAudioChunk | None] = asyncio.Queue()
        self._active_tasks: set[asyncio.Task[None]] = set()
        self._last_task: asyncio.Task[None] | None = None
        self._canceled_contexts: set[str] = set()
        self._closed = False

    async def connect(self) -> None:
        if not self.api_key:
            raise ValueError("SARVAM_API_KEY is not configured")
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=15.0)
            self._owns_client = True
        self._closed = False
        self._audio_queue = asyncio.Queue()
        logger.info(
            "Connected to Sarvam AI TTS (model=%s, speaker=%s, lang=%s)",
            self.model,
            self.speaker,
            self.language_code,
        )

    async def stream_text(
        self,
        text: str,
        context_id: str,
        is_final: bool = True,
        *,
        language: str | None = None,
    ) -> None:
        if self._closed or context_id in self._canceled_contexts:
            return

        clean_text = text.strip()
        # Sarvam rejects text without any letters (HTTP 400 "must contain at least one
        # character from the allowed languages"), e.g. a lone "." or "400". Skip it, but
        # still send the end-of-reply marker when this was the last piece.
        if not any(ch.isalpha() for ch in clean_text):
            if not is_final:
                return
            clean_text = ""

        # Sentences are synthesized in parallel for speed, but each one waits for the
        # previous one before queueing its audio, so the caller hears them in order.
        previous = self._last_task if self._last_task and not self._last_task.done() else None
        task = asyncio.create_task(
            self._synthesize_and_enqueue(
                clean_text, context_id, is_final, language=language, previous=previous
            ),
            name=f"sarvam_tts_{context_id}",
        )
        self._last_task = task
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    def build_payload(self, text: str, language: str | None = None) -> dict[str, Any]:
        """Construct the Sarvam TTS HTTP payload with dynamic language routing."""
        target_lang = self.language_code
        if language:
            code = language.lower().strip()
            if code in ("mr", "mr-in"):
                target_lang = "mr-IN"
            elif code in ("hi", "hi-in"):
                target_lang = "hi-IN"
            elif code in ("en", "en-in"):
                target_lang = "en-IN"

        return {
            "inputs": [text],
            "target_language_code": target_lang,
            "speaker": self.speaker,
            "pitch": 0,
            "pace": 1.0,
            "loudness": 1.0,
            "speech_sample_rate": self.sample_rate,
            "enable_preprocessing": True,
            "model": self.model,
        }

    async def _synthesize_and_enqueue(
        self,
        text: str,
        context_id: str,
        is_final: bool,
        language: str | None = None,
        previous: asyncio.Task[None] | None = None,
    ) -> None:
        if self._http_client is None:
            return

        if not text:
            # Nothing to say, only mark the end of the reply (after earlier sentences).
            if previous is not None:
                await asyncio.wait({previous})
            if is_final:
                await self._audio_queue.put(TTSAudioChunk(data=b"", context_id=context_id, is_final=True))
            return

        url = "https://api.sarvam.ai/text-to-speech"
        headers = {
            "api-subscription-key": self.api_key,
            "Content-Type": "application/json",
        }
        payload = self.build_payload(text, language=language)

        try:
            resp = await self._http_client.post(url, json=payload, headers=headers)
            if previous is not None:
                await asyncio.wait({previous})  # keep sentence order
            if resp.status_code >= 400:
                logger.warning("Sarvam TTS request failed (HTTP %d): %s", resp.status_code, resp.text[:200])
                if is_final:
                    await self._audio_queue.put(TTSAudioChunk(data=b"", context_id=context_id, is_final=True))
                return

            data = resp.json()
            audios = data.get("audios") or []
            if not audios or context_id in self._canceled_contexts:
                if is_final:
                    await self._audio_queue.put(TTSAudioChunk(data=b"", context_id=context_id, is_final=True))
                return

            raw_audio = base64.b64decode(audios[0])
            pcm_bytes = self._strip_wav_header(raw_audio)
            mulaw_bytes = pcm16_to_mulaw(pcm_bytes)

            chunk_size = 320  # 40ms frames @ 8kHz mu-law
            if not mulaw_bytes:
                if is_final:
                    await self._audio_queue.put(TTSAudioChunk(data=b"", context_id=context_id, is_final=True))
                return

            for i in range(0, len(mulaw_bytes), chunk_size):
                if context_id in self._canceled_contexts:
                    break
                is_chunk_final = is_final and (i + chunk_size >= len(mulaw_bytes))
                await self._audio_queue.put(
                    TTSAudioChunk(
                        data=mulaw_bytes[i : i + chunk_size],
                        context_id=context_id,
                        is_final=is_chunk_final,
                    )
                )

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Error synthesizing speech with Sarvam AI: %s", exc)
            if is_final:
                await self._audio_queue.put(TTSAudioChunk(data=b"", context_id=context_id, is_final=True))

    @staticmethod
    def _strip_wav_header(data: bytes) -> bytes:
        if data.startswith(b"RIFF"):
            idx = data.find(b"data")
            if idx != -1 and len(data) >= idx + 8:
                return data[idx + 8 :]
        return data

    async def cancel_context(self, context_id: str) -> None:
        self._canceled_contexts.add(context_id)
        for task in list(self._active_tasks):
            if task.get_name() == f"sarvam_tts_{context_id}":
                task.cancel()

    async def audio_chunks(self) -> AsyncIterator[TTSAudioChunk]:
        while not self._closed:
            chunk = await self._audio_queue.get()
            if chunk is None:
                break
            if chunk.context_id in self._canceled_contexts:
                continue
            yield chunk

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        for task in list(self._active_tasks):
            if not task.done():
                task.cancel()

        if self._owns_client and self._http_client:
            await self._http_client.aclose()
            self._http_client = None

        await self._audio_queue.put(None)


# ── 3. ElevenLabs Streaming TTS Client ──────────────────────────────────────


class ElevenLabsStreamingTTS:
    """
    Streaming TTS client for ElevenLabs (WebSocket bidirectional stream).
    Streams 8kHz mu-law audio natively using output_format='ulaw_8000'.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model_id: str | None = None,
        voice_id: str | None = None,
    ) -> None:
        self.api_key = api_key or (
            settings.ELEVENLABS_API_KEY.get_secret_value() if settings.ELEVENLABS_API_KEY else ""
        )
        self.model_id = model_id or getattr(settings, "ELEVENLABS_MODEL_ID", "eleven_flash_v2_5")
        self.voice_id = voice_id or getattr(settings, "ELEVENLABS_DEFAULT_VOICE_ID", "") or "21m00Tcm4TlvDq8ikWAM"
        self._ws: Any = None
        self._receive_task: asyncio.Task[None] | None = None
        self._audio_queue: asyncio.Queue[TTSAudioChunk | None] = asyncio.Queue()
        self._active_contexts: set[str] = set()
        self._canceled_contexts: set[str] = set()
        self._closed = False

    def build_ws_url(self) -> str:
        return (
            f"wss://api.elevenlabs.io/v1/text-to-speech/{self.voice_id}/stream-input"
            f"?model_id={self.model_id}&output_format=ulaw_8000"
        )

    async def connect(self) -> None:
        if not self.api_key:
            raise ValueError("ELEVENLABS_API_KEY is not configured")
        url = self.build_ws_url()
        headers = {"xi-api-key": self.api_key}
        sig = inspect.signature(websockets.connect)
        kwargs: dict[str, Any] = {"open_timeout": 10.0}
        if "additional_headers" in sig.parameters:
            kwargs["additional_headers"] = headers
        else:
            kwargs["extra_headers"] = headers
        try:
            self._ws = await websockets.connect(url, **kwargs)
            # Send initial BOS (Beginning of Stream)
            await self._ws.send(json.dumps({"text": " ", "voice_settings": {"stability": 0.5, "similarity_boost": 0.8}}))
            self._closed = False
            self._audio_queue = asyncio.Queue()
            self._receive_task = asyncio.create_task(self._reader_loop(), name="elevenlabs_tts_reader")
            logger.info("Connected to ElevenLabs TTS WebSocket (voice=%s, model=%s)", self.voice_id, self.model_id)
        except Exception as exc:
            logger.error("Failed to connect to ElevenLabs TTS WebSocket: %s", exc)
            raise

    async def stream_text(
        self,
        text: str,
        context_id: str,
        is_final: bool = True,
        *,
        language: str | None = None,
    ) -> None:
        clean_text = text.strip()
        if not clean_text or self._ws is None or self._closed or context_id in self._canceled_contexts:
            return
        self._active_contexts.add(context_id)
        payload = {
            "text": clean_text + " ",
            "try_trigger_generation": True,
        }
        try:
            await self._ws.send(json.dumps(payload))
            if is_final:
                await self._ws.send(json.dumps({"text": ""}))
        except Exception as exc:
            logger.warning("Failed to send text to ElevenLabs: %s", exc)

    async def cancel_context(self, context_id: str) -> None:
        self._canceled_contexts.add(context_id)
        self._active_contexts.discard(context_id)

    async def _reader_loop(self) -> None:
        try:
            async for raw_message in self._ws:
                if isinstance(raw_message, bytes):
                    raw_message = raw_message.decode("utf-8", errors="ignore")
                try:
                    data = json.loads(raw_message)
                except Exception:
                    continue
                audio_b64 = data.get("audio")
                is_final = bool(data.get("isFinal", False))
                audio_bytes = base64.b64decode(audio_b64) if audio_b64 else b""
                if audio_bytes or is_final:
                    ctx_id = next(iter(self._active_contexts), "ctx_default")
                    if is_final:
                        self._active_contexts.discard(ctx_id)
                    chunk = TTSAudioChunk(
                        data=audio_bytes,
                        context_id=ctx_id,
                        is_final=is_final,
                    )
                    await self._audio_queue.put(chunk)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._closed:
                logger.warning("ElevenLabs reader loop error: %s", exc)
        finally:
            await self._audio_queue.put(None)

    async def audio_chunks(self) -> AsyncIterator[TTSAudioChunk]:
        while not self._closed:
            chunk = await self._audio_queue.get()
            if chunk is None:
                break
            if chunk.context_id in self._canceled_contexts:
                continue
            yield chunk

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._ws:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._receive_task and not self._receive_task.done():
            self._receive_task.cancel()
        await self._audio_queue.put(None)


# ── 4. Mock TTS Client (for offline unit tests & simulation) ─────────────────


class MockStreamingTTS:
    """Mock TTS client yielding deterministic dummy audio chunks for offline tests."""

    def __init__(self, chunk_size: int = 160) -> None:
        self.chunk_size = chunk_size
        self.streamed_texts: list[tuple[str, str, bool]] = []
        self.canceled_contexts: list[str] = []
        self._audio_queue: asyncio.Queue[TTSAudioChunk | None] | None = None
        self._closed = False

    async def connect(self) -> None:
        self._closed = False
        self._audio_queue = asyncio.Queue()

    @property
    def audio_queue(self) -> asyncio.Queue[TTSAudioChunk | None]:
        if self._audio_queue is None:
            self._audio_queue = asyncio.Queue()
        return self._audio_queue

    async def stream_text(
        self,
        text: str,
        context_id: str,
        is_final: bool = True,
        *,
        language: str | None = None,
    ) -> None:
        self.streamed_texts.append((text, context_id, is_final))
        # Emit a simulated 20ms mu-law audio chunk (160 bytes)
        chunk = TTSAudioChunk(
            data=b"\xff" * self.chunk_size,
            context_id=context_id,
            is_final=is_final,
        )
        await self.audio_queue.put(chunk)

    async def cancel_context(self, context_id: str) -> None:
        self.canceled_contexts.append(context_id)

    async def audio_chunks(self) -> AsyncIterator[TTSAudioChunk]:
        while not self._closed:
            chunk = await self.audio_queue.get()
            if chunk is None:
                break
            yield chunk

    async def close(self) -> None:
        self._closed = True
        await self.audio_queue.put(None)


# ── 5. Pluggable TTS Provider Registry ──────────────────────────────────────

TTSFactory = Callable[..., StreamingTTSClient]
_tts_factories: dict[str, TTSFactory] = {
    "cartesia": lambda **kw: CartesiaStreamingTTS(**kw),
    "sarvam": lambda **kw: SarvamStreamingTTS(**kw),
    "elevenlabs": lambda **kw: ElevenLabsStreamingTTS(**kw),
    "mock": lambda **kw: MockStreamingTTS(**kw),
}


def register_tts_provider(name: str, factory: TTSFactory) -> None:
    """Register a custom streaming TTS provider (e.g. Smallest.ai, ElevenLabs, Deepgram Aura)."""
    _tts_factories[name.lower().strip()] = factory


def get_tts_client(provider: str | None = None, **kwargs: Any) -> StreamingTTSClient:
    """Instantiate a streaming TTS client based on settings.TTS_PROVIDER or parameter."""
    key = (provider or settings.TTS_PROVIDER).lower().strip()
    factory = _tts_factories.get(key) or _tts_factories["cartesia"]
    return factory(**kwargs)
