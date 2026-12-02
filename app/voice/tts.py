"""Text-to-Speech (TTS) Service.

Synthesizes LLM responses into 16-bit linear PCM audio for telephony streaming.
Cascading fallback:
1. Cartesia Sonic-2 (Primary: low latency ~100-150ms TTFB, 8kHz PCM directly)
2. ElevenLabs Flash v2.5 (Secondary hot standby)
3. Mock fallback for dev/testing when keys are not configured.
"""

import httpx
import logging
from typing import Optional

from app.config import get_settings
from app.voice.audio_utils import ulaw_to_pcm16, resample_pcm16

logger = logging.getLogger(__name__)


class TTSService:
    """Manages audio speech synthesis with automatic provider fallback."""

    def __init__(self, http_client: Optional[httpx.AsyncClient] = None) -> None:
        self.settings = get_settings()
        self._external_client = http_client

    async def synthesize(
        self,
        text: str,
        voice_id: Optional[str] = None,
        target_sample_rate: int = 8000,
    ) -> bytes:
        """Synthesize text into 16-bit linear PCM audio bytes.

        Returns:
            16-bit linear PCM audio bytes at target_sample_rate.
        """
        clean_text = text.strip()
        if not clean_text:
            return b""

        client = self._external_client or httpx.AsyncClient(timeout=8.0)
        should_close = self._external_client is None

        try:
            # 1. Try Cartesia Sonic-2
            cartesia_key = (
                self.settings.CARTESIA_API_KEY.get_secret_value()
                if self.settings.CARTESIA_API_KEY
                else None
            )
            if cartesia_key:
                try:
                    pcm = await self._synthesize_cartesia(
                        client=client,
                        text=clean_text,
                        api_key=cartesia_key,
                        voice_id=voice_id or self.settings.CARTESIA_VOICE_ID or "a0e99841-438c-4a64-b679-ae501e7d6091",
                        sample_rate=target_sample_rate,
                    )
                    if pcm:
                        return pcm
                except Exception as exc:
                    logger.warning("Cartesia TTS failed, falling back to ElevenLabs: %s", exc)

            # 2. Try ElevenLabs Flash v2.5
            eleven_key = (
                self.settings.ELEVENLABS_API_KEY.get_secret_value()
                if self.settings.ELEVENLABS_API_KEY
                else None
            )
            if eleven_key:
                try:
                    pcm = await self._synthesize_elevenlabs(
                        client=client,
                        text=clean_text,
                        api_key=eleven_key,
                        voice_id=voice_id or self.settings.ELEVENLABS_DEFAULT_VOICE_ID or "21m00Tcm4TlvDq8ikWAM",
                        sample_rate=target_sample_rate,
                    )
                    if pcm:
                        return pcm
                except Exception as exc:
                    logger.warning("ElevenLabs TTS failed: %s", exc)

            # 3. Dev / testing fallback: generate silence or empty bytes
            logger.debug("No TTS provider returned audio; returning empty.")
            return b""

        finally:
            if should_close:
                await client.aclose()

    async def _synthesize_cartesia(
        self,
        client: httpx.AsyncClient,
        text: str,
        api_key: str,
        voice_id: str,
        sample_rate: int,
    ) -> bytes:
        """Call Cartesia REST TTS bytes endpoint."""
        url = "https://api.cartesia.ai/tts/bytes"
        headers = {
            "X-API-Key": api_key,
            "Cartesia-Version": "2024-06-10",
            "Content-Type": "application/json",
        }
        payload = {
            "model_id": self.settings.CARTESIA_MODEL_ID or "sonic-2",
            "transcript": text,
            "voice": {
                "mode": "id",
                "id": voice_id,
            },
            "output_format": {
                "container": "raw",
                "encoding": "pcm_s16le",
                "sample_rate": sample_rate,
            },
        }
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        return resp.content

    async def _synthesize_elevenlabs(
        self,
        client: httpx.AsyncClient,
        text: str,
        api_key: str,
        voice_id: str,
        sample_rate: int,
    ) -> bytes:
        """Call ElevenLabs REST stream endpoint with ulaw_8000 or pcm_16000."""
        # Request ulaw_8000 from ElevenLabs if target is 8000Hz, then convert to pcm16
        format_param = "ulaw_8000" if sample_rate == 8000 else "pcm_16000"
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream?output_format={format_param}"
        headers = {
            "xi-api-key": api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "text": text,
            "model_id": self.settings.ELEVENLABS_MODEL_ID or "eleven_flash_v2_5",
        }
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()

        if format_param == "ulaw_8000":
            return ulaw_to_pcm16(resp.content)
        elif sample_rate == 8000:
            resampled, _ = resample_pcm16(resp.content, in_rate=16000, out_rate=8000)
            return resampled
        return resp.content
