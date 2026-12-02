"""
Streaming Speech-to-Text (STT) Client for real-time live calls.

Primary Provider: Deepgram Nova-3 over persistent WebSocket (wss://api.deepgram.com/v1/listen).
Supports:
  - Streaming 8kHz G.711 mu-law (direct from telecom without transcoding) or 16kHz linear PCM
  - Real-time Interim and Final transcript streaming
  - End-of-speech silence detection (`speech_final=True`, `endpointing=300ms`)
  - Instant VAD events (`SpeechStarted` / `UtteranceEnd`) for prompt barge-in triggering
  - Pluggable STT provider registry with mock support for offline testing
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import struct
import urllib.parse
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

import httpx
import websockets

from app.config import settings
from app.voice.protocol import mulaw_to_pcm16

logger = logging.getLogger("vocai.voice.stt")

STTEventType = Literal["transcript", "speech_started", "speech_ended", "error", "closed"]


@dataclass
class STTWord:
    word: str
    start: float
    end: float
    confidence: float


@dataclass
class STTEvent:
    event_type: STTEventType
    transcript: str = ""
    is_final: bool = False
    speech_final: bool = False
    confidence: float = 0.0
    duration: float = 0.0
    words: list[STTWord] = field(default_factory=list)
    raw_payload: dict[str, Any] | None = None


@runtime_checkable
class StreamingSTTClient(Protocol):
    """Interface for any streaming STT provider (Deepgram, AssemblyAI, WhisperLive, etc.)."""

    async def connect(self) -> None:
        """Establish persistent WebSocket connection to the speech engine."""
        ...

    async def send_audio(self, chunk: bytes) -> None:
        """Send a chunk of raw telephony audio (e.g. 20ms of 8kHz mu-law)."""
        ...

    async def events(self) -> AsyncIterator[STTEvent]:
        """Yield real-time transcript & VAD events as they arrive."""
        ...

    async def close(self) -> None:
        """Gracefully close the speech stream."""
        ...


class DeepgramStreamingSTT:
    """
    Production-grade streaming STT client for Deepgram Nova-3.
    Connects to wss://api.deepgram.com/v1/listen and parses real-time utterances.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model: str = "nova-3",
        encoding: str = "mulaw",
        sample_rate: int = 8000,
        channels: int = 1,
        language: str | None = "multi",
        endpointing_ms: int = 300,
        punctuate: bool = True,
        smart_format: bool = True,
        vad_events: bool = True,
    ) -> None:
        self.api_key = api_key or (settings.DEEPGRAM_API_KEY.get_secret_value() if settings.DEEPGRAM_API_KEY else "")
        self.model = model
        self.encoding = encoding
        self.sample_rate = sample_rate
        self.channels = channels
        self.language = language
        self.endpointing_ms = endpointing_ms
        self.punctuate = punctuate
        self.smart_format = smart_format
        self.vad_events = vad_events

        self._ws: Any = None
        self._receive_task: asyncio.Task[None] | None = None
        self._event_queue: asyncio.Queue[STTEvent] = asyncio.Queue()
        self._closed = False

    def build_ws_url(self) -> str:
        """Construct the query string for Deepgram streaming WebSocket."""
        params: dict[str, Any] = {
            "model": self.model,
            "encoding": self.encoding,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "interim_results": "true",
            "punctuate": "true" if self.punctuate else "false",
            "smart_format": "true" if self.smart_format else "false",
            "endpointing": str(self.endpointing_ms),
            "vad_events": "true" if self.vad_events else "false",
            # Send UtteranceEnd after 1 s without new words, even when background noise
            # stops `endpointing` from ever detecting silence (needs interim_results=true).
            "utterance_end_ms": "1000",
        }
        effective_lang = self.language
        if effective_lang in ("auto", "multilingual", "multi"):
            effective_lang = "multi"
        if effective_lang:
            params["language"] = effective_lang

        return f"wss://api.deepgram.com/v1/listen?{urllib.parse.urlencode(params)}"

    async def connect(self) -> None:
        """Connect to Deepgram WebSocket and launch background reader."""
        if not self.api_key:
            raise ValueError("DEEPGRAM_API_KEY is not configured")

        url = self.build_ws_url()
        headers = {"Authorization": f"Token {self.api_key}"}

        # Compatible with both websockets 13/14/17 and older versions
        sig = inspect.signature(websockets.connect)
        kwargs: dict[str, Any] = {"open_timeout": 10.0}
        if "additional_headers" in sig.parameters:
            kwargs["additional_headers"] = headers
        else:
            kwargs["extra_headers"] = headers

        try:
            self._ws = await websockets.connect(url, **kwargs)
            self._closed = False
            self._event_queue = asyncio.Queue()
            self._receive_task = asyncio.create_task(self._reader_loop(), name="deepgram_stt_reader")
            logger.info("Connected to Deepgram STT stream (model=%s, lang=%s)", self.model, self.language)
        except Exception as exc:
            logger.error("Failed to connect to Deepgram STT WebSocket: %s", exc)
            raise

    async def send_audio(self, chunk: bytes) -> None:
        """Stream binary audio chunk to Deepgram."""
        if self._ws is None or self._closed:
            return
        try:
            await self._ws.send(chunk)
        except Exception as exc:
            logger.warning("Error sending audio chunk to Deepgram: %s", exc)
            await self._event_queue.put(STTEvent(event_type="error", transcript=str(exc)))

    async def _reader_loop(self) -> None:
        """Continuously receive JSON frames from Deepgram and map them to STTEvent objects."""
        try:
            async for raw_message in self._ws:
                if isinstance(raw_message, bytes):
                    raw_message = raw_message.decode("utf-8", errors="ignore")
                event = self._parse_deepgram_frame(raw_message)
                if event:
                    await self._event_queue.put(event)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._closed:
                logger.warning("Deepgram reader loop exited with error: %s", exc)
                await self._event_queue.put(STTEvent(event_type="error", transcript=str(exc)))
        finally:
            await self._event_queue.put(STTEvent(event_type="closed"))

    def _parse_deepgram_frame(self, raw_json_str: str) -> STTEvent | None:
        """Parse Deepgram JSON message into normalized STTEvent."""
        try:
            data = json.loads(raw_json_str)
        except Exception:
            return None

        msg_type = data.get("type", "")

        # 1. Voice Activity Detection events
        if msg_type == "SpeechStarted":
            return STTEvent(event_type="speech_started", raw_payload=data)

        if msg_type == "UtteranceEnd":
            return STTEvent(event_type="speech_ended", speech_final=True, raw_payload=data)

        # 2. Results (Transcript)
        if msg_type == "Results" or "channel" in data:
            channel = data.get("channel", {})
            alts = channel.get("alternatives", [])
            if not alts:
                return None

            primary = alts[0]
            transcript = (primary.get("transcript") or "").strip()
            confidence = float(primary.get("confidence") or 0.0)
            is_final = bool(data.get("is_final", False))
            speech_final = bool(data.get("speech_final", False))
            duration = float(data.get("duration", 0.0))

            words_data = primary.get("words", [])
            words = [
                STTWord(
                    word=w.get("word", ""),
                    start=float(w.get("start", 0.0)),
                    end=float(w.get("end", 0.0)),
                    confidence=float(w.get("confidence", 0.0)),
                )
                for w in words_data
            ]

            # Don't emit empty interim pulses if there's no text
            if not transcript and not speech_final:
                return None

            return STTEvent(
                event_type="transcript",
                transcript=transcript,
                is_final=is_final,
                speech_final=speech_final,
                confidence=confidence,
                duration=duration,
                words=words,
                raw_payload=data,
            )

        return None

    async def events(self) -> AsyncIterator[STTEvent]:
        """Async generator yielding incoming speech events until stream ends."""
        while not self._closed:
            event = await self._event_queue.get()
            if event.event_type == "closed":
                break
            yield event

    async def close(self) -> None:
        """Close Deepgram WebSocket stream."""
        if self._closed:
            return
        self._closed = True

        if self._ws:
            try:
                # Deepgram protocol: send empty byte string or CloseStream JSON
                await self._ws.send(json.dumps({"type": "CloseStream"}))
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


# ── 2. Mock STT Client (for automated unit tests and offline simulation) ─────


def _pcm16_to_wav(pcm_bytes: bytes, sample_rate: int = 8000, channels: int = 1) -> bytes:
    """Prepend a standard 44-byte RIFF WAV header to raw PCM16 samples."""
    byte_rate = sample_rate * channels * 2
    block_align = channels * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + len(pcm_bytes),
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM format
        channels,
        sample_rate,
        byte_rate,
        block_align,
        16,  # 16-bit
        b"data",
        len(pcm_bytes),
    )
    return header + pcm_bytes


# ── 2. Groq Whisper STT Client ──────────────────────────────────────────────


class GroqWhisperSTT:
    """
    Streaming STT client using Groq Whisper (whisper-large-v3-turbo).
    Buffers incoming telephony audio and executes ultra-fast transcription on Groq.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model: str | None = None,
        language: str | None = "en",
        http_client: httpx.AsyncClient | None = None,
        buffer_flush_sec: float = 1.5,
    ) -> None:
        self.api_key = api_key or (settings.GROQ_API_KEY.get_secret_value() if settings.GROQ_API_KEY else "")
        self.model = model or getattr(settings, "GROQ_STT_MODEL", "whisper-large-v3-turbo")
        self.language = language
        self._http_client = http_client
        self._owns_client = False
        self._buffer_flush_sec = buffer_flush_sec
        self._audio_buffer = bytearray()
        self._event_queue: asyncio.Queue[STTEvent] = asyncio.Queue()
        self._flush_task: asyncio.Task[None] | None = None
        self._closed = False
        self._speech_started_emitted = False

    async def connect(self) -> None:
        if not self.api_key:
            raise ValueError("GROQ_API_KEY is not configured")
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=10.0)
            self._owns_client = True
        self._closed = False
        self._flush_task = asyncio.create_task(self._periodic_flush_loop(), name="groq_whisper_flusher")
        logger.info("Connected Groq Whisper STT (model=%s)", self.model)

    async def send_audio(self, chunk: bytes) -> None:
        if self._closed or not chunk:
            return
        if not self._speech_started_emitted:
            self._speech_started_emitted = True
            await self._event_queue.put(STTEvent(event_type="speech_started"))
        self._audio_buffer.extend(chunk)

    async def _periodic_flush_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self._buffer_flush_sec)
                await self._flush_and_transcribe()
        except asyncio.CancelledError:
            pass

    async def _flush_and_transcribe(self) -> None:
        if len(self._audio_buffer) < 4000:
            return
        audio_chunk = bytes(self._audio_buffer)
        self._audio_buffer.clear()
        self._speech_started_emitted = False

        pcm16 = mulaw_to_pcm16(audio_chunk)
        wav_bytes = _pcm16_to_wav(pcm16, sample_rate=8000, channels=1)

        url = "https://api.groq.com/openai/v1/audio/transcriptions"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        data: dict[str, str] = {"model": self.model}
        if self.language:
            data["language"] = self.language

        try:
            if self._http_client:
                resp = await self._http_client.post(url, headers=headers, files=files, data=data)
                if resp.status_code == 200:
                    text = (resp.json().get("text") or "").strip()
                    if text:
                        await self._event_queue.put(
                            STTEvent(
                                event_type="transcript",
                                transcript=text,
                                is_final=True,
                                speech_final=True,
                            )
                        )
        except Exception as exc:
            logger.warning("Groq Whisper transcription failed: %s", exc)

    async def events(self) -> AsyncIterator[STTEvent]:
        while not self._closed:
            event = await self._event_queue.get()
            if event.event_type == "closed":
                break
            yield event

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._flush_task and not self._flush_task.done():
            self._flush_task.cancel()
        if self._audio_buffer:
            await self._flush_and_transcribe()
        if self._owns_client and self._http_client:
            await self._http_client.aclose()
            self._http_client = None
        await self._event_queue.put(STTEvent(event_type="closed"))


# ── 3. Sarvam AI STT Client (Indian Languages) ──────────────────────────────


class SarvamStreamingSTT:
    """
    Streaming STT client for Sarvam AI (Saaras model).
    Specialized for Indian accents and multilingual speech (Hindi, Marathi, English).
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model: str = "saaras:v1",
        language_code: str = "hi-IN",
        http_client: httpx.AsyncClient | None = None,
        buffer_flush_sec: float = 1.5,
    ) -> None:
        self.api_key = api_key or (settings.SARVAM_API_KEY.get_secret_value() if getattr(settings, "SARVAM_API_KEY", None) else "")
        self.model = model
        self.language_code = language_code
        self._http_client = http_client
        self._owns_client = False
        self._buffer_flush_sec = buffer_flush_sec
        self._audio_buffer = bytearray()
        self._event_queue: asyncio.Queue[STTEvent] = asyncio.Queue()
        self._flush_task: asyncio.Task[None] | None = None
        self._closed = False
        self._speech_started_emitted = False

    async def connect(self) -> None:
        if not self.api_key:
            raise ValueError("SARVAM_API_KEY is not configured")
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=10.0)
            self._owns_client = True
        self._closed = False
        self._flush_task = asyncio.create_task(self._periodic_flush_loop(), name="sarvam_stt_flusher")
        logger.info("Connected Sarvam AI STT (model=%s, lang=%s)", self.model, self.language_code)

    async def send_audio(self, chunk: bytes) -> None:
        if self._closed or not chunk:
            return
        if not self._speech_started_emitted:
            self._speech_started_emitted = True
            await self._event_queue.put(STTEvent(event_type="speech_started"))
        self._audio_buffer.extend(chunk)

    async def _periodic_flush_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self._buffer_flush_sec)
                await self._flush_and_transcribe()
        except asyncio.CancelledError:
            pass

    async def _flush_and_transcribe(self) -> None:
        if len(self._audio_buffer) < 4000:
            return
        audio_chunk = bytes(self._audio_buffer)
        self._audio_buffer.clear()
        self._speech_started_emitted = False

        pcm16 = mulaw_to_pcm16(audio_chunk)
        wav_bytes = _pcm16_to_wav(pcm16, sample_rate=8000, channels=1)

        url = "https://api.sarvam.ai/speech-to-text"
        headers = {"api-subscription-key": self.api_key}
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        data: dict[str, str] = {
            "model": self.model,
            "language_code": self.language_code,
            "with_diarization": "false",
        }

        try:
            if self._http_client:
                resp = await self._http_client.post(url, headers=headers, files=files, data=data)
                if resp.status_code == 200:
                    text = (resp.json().get("transcript") or "").strip()
                    if text:
                        await self._event_queue.put(
                            STTEvent(
                                event_type="transcript",
                                transcript=text,
                                is_final=True,
                                speech_final=True,
                            )
                        )
        except Exception as exc:
            logger.warning("Sarvam STT transcription failed: %s", exc)

    async def events(self) -> AsyncIterator[STTEvent]:
        while not self._closed:
            event = await self._event_queue.get()
            if event.event_type == "closed":
                break
            yield event

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._flush_task and not self._flush_task.done():
            self._flush_task.cancel()
        if self._audio_buffer:
            await self._flush_and_transcribe()
        if self._owns_client and self._http_client:
            await self._http_client.aclose()
            self._http_client = None
        await self._event_queue.put(STTEvent(event_type="closed"))


# ── 4. Mock STT Client (for automated unit tests and offline simulation) ─────


class MockStreamingSTT:
    """Mock STT client yielding predetermined transcripts for testing and simulation."""

    def __init__(self, predefined_events: list[STTEvent] | None = None) -> None:
        self.predefined_events = predefined_events or [
            STTEvent(event_type="speech_started"),
            STTEvent(event_type="transcript", transcript="Hello", is_final=False),
            STTEvent(event_type="transcript", transcript="Hello, how can I pay?", is_final=True, speech_final=True),
        ]
        self.sent_audio: list[bytes] = []
        self._event_queue: asyncio.Queue[STTEvent] | None = None
        self._closed = False

    async def connect(self) -> None:
        self._closed = False
        self._event_queue = asyncio.Queue()
        for ev in self.predefined_events:
            await self._event_queue.put(ev)

    async def send_audio(self, chunk: bytes) -> None:
        self.sent_audio.append(chunk)

    async def events(self) -> AsyncIterator[STTEvent]:
        if self._event_queue is None:
            self._event_queue = asyncio.Queue()
        while not self._closed and not self._event_queue.empty():
            yield await self._event_queue.get()

    async def close(self) -> None:
        self._closed = True


# ── 5. Pluggable STT Provider Registry ──────────────────────────────────────

STTFactory = Callable[..., StreamingSTTClient]
_stt_factories: dict[str, STTFactory] = {
    "deepgram": lambda **kw: DeepgramStreamingSTT(**kw),
    "groq": lambda **kw: GroqWhisperSTT(**kw),
    "sarvam": lambda **kw: SarvamStreamingSTT(**kw),
    "mock": lambda **kw: MockStreamingSTT(**kw),
}


def register_stt_provider(name: str, factory: STTFactory) -> None:
    """Register a custom streaming STT provider (e.g. AssemblyAI, WhisperLive, Sarvam)."""
    _stt_factories[name.lower().strip()] = factory


def get_stt_client(provider: str | None = None, **kwargs: Any) -> StreamingSTTClient:
    """Instantiate a streaming STT client based on settings.STT_PROVIDER or parameter."""
    key = (provider or settings.STT_PROVIDER).lower().strip()
    factory = _stt_factories.get(key) or _stt_factories["deepgram"]
    return factory(**kwargs)
