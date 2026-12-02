"""Speech-to-Text (STT) Service.

Implements resilient transcription with cascading fallback:
1. Deepgram Nova-3 (fast, low-latency telephony speech model)
2. Groq Whisper (whisper-large-v3-turbo fallback)
3. Mock fallback for local dev / testing when no API keys are present.
"""

import io
import wave
import httpx
import logging
from typing import Optional

from app.config import get_settings

logger = logging.getLogger(__name__)


def pcm16_to_wav(pcm_bytes: bytes, sample_rate: int = 8000, channels: int = 1) -> bytes:
    """Wrap raw 16-bit PCM bytes into a standard RIFF WAV container in-memory."""
    if not pcm_bytes:
        return b""
    wav_io = io.BytesIO()
    with wave.open(wav_io, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)  # 16-bit = 2 bytes per sample
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return wav_io.getvalue()


class STTService:
    """Manages audio transcription with automatic fallback between providers."""

    def __init__(self, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self.settings = get_settings()
        self._external_client = http_client

    async def transcribe(
        self,
        pcm_bytes: bytes,
        sample_rate: int = 8000,
    ) -> str:
        """Transcribe 16-bit linear PCM audio into text.

        Tries Deepgram Nova-3 first, then Groq Whisper as fallback.
        """
        if not pcm_bytes or len(pcm_bytes) < 320:
            # Audio is too short to contain audible speech (less than 20ms)
            return ""

        client = self._external_client or httpx.AsyncClient(timeout=5.0)
        should_close = self._external_client is None

        try:
            # 1. Try Deepgram Nova-3
            deepgram_key = (
                self.settings.DEEPGRAM_API_KEY.get_secret_value()
                if self.settings.DEEPGRAM_API_KEY
                else None
            )
            if deepgram_key:
                try:
                    text = await self._transcribe_deepgram(
                        client=client,
                        pcm_bytes=pcm_bytes,
                        sample_rate=sample_rate,
                        api_key=deepgram_key,
                    )
                    if text:
                        return text
                except Exception as exc:
                    logger.warning("Deepgram STT failed, falling back to Groq: %s", exc)

            # 2. Try Groq Whisper Fallback
            groq_key = (
                self.settings.GROQ_API_KEY.get_secret_value()
                if self.settings.GROQ_API_KEY
                else None
            )
            if groq_key:
                try:
                    text = await self._transcribe_groq(
                        client=client,
                        pcm_bytes=pcm_bytes,
                        sample_rate=sample_rate,
                        api_key=groq_key,
                    )
                    if text:
                        return text
                except Exception as exc:
                    logger.warning("Groq Whisper STT failed: %s", exc)

            # 3. Fallback when keys are missing or calls fail in dev
            logger.debug("No STT provider returned text; returning empty.")
            return ""

        finally:
            if should_close:
                await client.aclose()

    async def _transcribe_deepgram(
        self,
        client: httpx.AsyncClient,
        pcm_bytes: bytes,
        sample_rate: int,
        api_key: str,
    ) -> str:
        """Call Deepgram Nova-3 REST API with raw PCM."""
        model = self.settings.DEEPGRAM_MODEL or "nova-3"
        url = (
            f"https://api.deepgram.com/v1/listen"
            f"?model={model}"
            f"&encoding=linear16"
            f"&sample_rate={sample_rate}"
            f"&smart_format=true"
            f"&endpointing=300"
        )
        headers = {
            "Authorization": f"Token {api_key}",
            "Content-Type": "audio/raw",
        }
        resp = await client.post(url, content=pcm_bytes, headers=headers)
        resp.raise_for_status()
        data = resp.json()

        # Deepgram response schema: results.channels[0].alternatives[0].transcript
        channels = data.get("results", {}).get("channels", [])
        if channels:
            alts = channels[0].get("alternatives", [])
            if alts:
                return alts[0].get("transcript", "").strip()
        return ""

    async def _transcribe_groq(
        self,
        client: httpx.AsyncClient,
        pcm_bytes: bytes,
        sample_rate: int,
        api_key: str,
    ) -> str:
        """Call Groq Whisper API with in-memory WAV."""
        wav_data = pcm16_to_wav(pcm_bytes, sample_rate=sample_rate)
        url = f"{self.settings.GROQ_BASE_URL.rstrip('/')}/audio/transcriptions"
        headers = {
            "Authorization": f"Bearer {api_key}",
        }
        model = self.settings.GROQ_STT_MODEL or "whisper-large-v3-turbo"
        files = {
            "file": ("audio.wav", wav_data, "audio/wav"),
        }
        data = {
            "model": model,
            "response_format": "json",
        }
        resp = await client.post(url, headers=headers, files=files, data=data)
        resp.raise_for_status()
        res_json = resp.json()
        return res_json.get("text", "").strip()
