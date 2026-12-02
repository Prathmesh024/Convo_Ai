"""
Audio codecs, base64 formatting, and Telephony WebSocket protocol envelopes.

Handles:
  1. G.711 mu-law (8kHz) <-> Linear PCM16 (8kHz / 16kHz) conversion without deprecated audioop.
  2. Telephony WebSocket event framing (Exotel / Twilio / Plivo):
     - Inbound:  "connected", "start", "media", "stop", "mark"
     - Outbound: "media" (streaming audio back), "clear" (instant barge-in drop), "mark"
"""

from __future__ import annotations

import base64
import json
import struct
from dataclasses import dataclass
from typing import Any, Literal


# ── 1. ITU-T G.711 mu-law Lookup Tables & Codecs ─────────────────────────────
# Python 3.13 removed `audioop`. We use precomputed lookup tables for O(1)
# conversion speed that runs reliably on all Python versions.

_BIAS = 0x84
_CLIP = 32635


def _build_mulaw_to_pcm16_table() -> list[int]:
    """Precompute 256-entry lookup table: 8-bit mu-law byte -> signed 16-bit PCM integer."""
    table: list[int] = []
    for i in range(256):
        u = ~i & 0xFF
        t = ((u & 0x0F) << 3) + _BIAS
        t <<= (u & 0x70) >> 4
        table.append((_BIAS - t) if (u & 0x80) else (t - _BIAS))
    return table


_MULAW_TO_PCM16_TABLE: list[int] = _build_mulaw_to_pcm16_table()


def mulaw_to_pcm16(mulaw_bytes: bytes) -> bytes:
    """
    Decode 8-bit ITU-T G.711 mu-law audio bytes into 16-bit signed linear PCM (little-endian).
    Input:  N bytes of mu-law @ 8000 Hz.
    Output: 2*N bytes of signed 16-bit linear PCM @ 8000 Hz.
    """
    if not mulaw_bytes:
        return b""
    pcm_samples = [_MULAW_TO_PCM16_TABLE[b] for b in mulaw_bytes]
    return struct.pack(f"<{len(pcm_samples)}h", *pcm_samples)


def _pcm_sample_to_mulaw(sample: int) -> int:
    """Encode a single 16-bit signed integer (-32768..32767) into an 8-bit mu-law byte."""
    if sample < 0:
        sample = -sample
        sign = 0x80
    else:
        sign = 0x00

    if sample > _CLIP:
        sample = _CLIP
    sample += _BIAS

    exponent = 7
    exp_mask = 0x4000
    while (sample & exp_mask) == 0 and exponent > 0:
        exponent -= 1
        exp_mask >>= 1

    mantissa = (sample >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


def pcm16_to_mulaw(pcm_bytes: bytes) -> bytes:
    """
    Encode 16-bit signed linear PCM (little-endian) into 8-bit ITU-T G.711 mu-law audio.
    Input:  2*N bytes of signed 16-bit linear PCM @ 8000 Hz.
    Output: N bytes of mu-law @ 8000 Hz.
    """
    if not pcm_bytes:
        return b""
    sample_count = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{sample_count}h", pcm_bytes[: sample_count * 2])
    return bytes(_pcm_sample_to_mulaw(s) for s in samples)


# ── 2. Sample-Rate Conversion (Linear Interpolation) ─────────────────────────


def resample_pcm16_8k_to_16k(pcm_8k: bytes) -> bytes:
    """
    Upsample 16-bit mono linear PCM from 8kHz to 16kHz (2x sample rate) via linear interpolation.
    Used when feeding telephony audio to STT models that perform best at 16kHz.
    """
    if not pcm_8k:
        return b""
    n_samples = len(pcm_8k) // 2
    samples = struct.unpack(f"<{n_samples}h", pcm_8k[: n_samples * 2])
    out = []
    for i in range(n_samples - 1):
        s1 = samples[i]
        s2 = samples[i + 1]
        out.append(s1)
        out.append((s1 + s2) // 2)
    if n_samples > 0:
        out.append(samples[-1])
        out.append(samples[-1])
    return struct.pack(f"<{len(out)}h", *out)


def resample_pcm16_16k_to_8k(pcm_16k: bytes) -> bytes:
    """
    Downsample 16-bit mono linear PCM from 16kHz to 8kHz by picking every 2nd sample.
    Used when TTS models output 16kHz audio before compressing to telephony 8kHz mu-law.
    """
    if not pcm_16k:
        return b""
    n_samples = len(pcm_16k) // 2
    samples = struct.unpack(f"<{n_samples}h", pcm_16k[: n_samples * 2])
    downsampled = samples[::2]
    return struct.pack(f"<{len(downsampled)}h", *downsampled)


# ── 3. Base64 & Audio Chunk Utilities ────────────────────────────────────────


def base64_to_bytes(b64_str: str) -> bytes:
    """Decode a base64-encoded audio payload string into raw bytes."""
    return base64.b64decode(b64_str.strip())


def bytes_to_base64(data: bytes) -> str:
    """Encode raw audio bytes into an ASCII base64 string."""
    return base64.b64encode(data).decode("ascii")


def audio_duration_ms(byte_count: int, sample_rate: int = 8000, bytes_per_sample: int = 1) -> float:
    """Calculate the duration in milliseconds of an audio buffer given sample rate and bytes per sample."""
    samples = byte_count / bytes_per_sample
    return (samples / sample_rate) * 1000.0


# ── 4. Telephony Protocol Envelopes (Exotel / Twilio / Plivo) ────────────────


TelephonyEventType = Literal["connected", "start", "media", "stop", "mark", "clear"]


@dataclass
class StartEventData:
    stream_sid: str
    call_sid: str
    from_number: str
    to_number: str
    custom_field: str | None = None
    account_sid: str | None = None


@dataclass
class MediaEventData:
    stream_sid: str
    payload_b64: str
    timestamp_ms: int = 0
    chunk_index: int = 0


@dataclass
class ParsedTelephonyEvent:
    event_type: TelephonyEventType | str
    stream_sid: str | None = None
    start_data: StartEventData | None = None
    media_data: MediaEventData | None = None
    raw_json: dict[str, Any] | None = None


def parse_telephony_event(raw_text: str | bytes) -> ParsedTelephonyEvent:
    """
    Parse an incoming JSON WebSocket message from Exotel / Twilio / Plivo.
    Standard envelopes:
      - {"event": "connected", "protocol": "Call", "version": "1.0.0"}
      - {"event": "start", "streamSid": "...", "start": {"callSid": "...", "customField": "call_123"}}
      - {"event": "media", "streamSid": "...", "media": {"payload": "<base64>", "timestamp": 123}}
      - {"event": "stop", "streamSid": "..."}
      - {"event": "mark", "streamSid": "...", "mark": {"name": "..."}}
    """
    try:
        data: dict[str, Any] = json.loads(raw_text)
    except Exception as exc:
        raise ValueError(f"Invalid JSON in telephony WebSocket frame: {exc}") from exc

    event = str(data.get("event", "")).lower()
    stream_sid = data.get("streamSid") or data.get("stream_sid")

    if event == "start":
        sub = data.get("start", {})
        start_data = StartEventData(
            stream_sid=stream_sid or sub.get("streamSid") or "",
            call_sid=sub.get("callSid") or sub.get("call_sid") or "",
            from_number=sub.get("from") or sub.get("from_number") or "",
            to_number=sub.get("to") or sub.get("to_number") or "",
            custom_field=sub.get("customField") or sub.get("custom_field") or sub.get("CustomField"),
            account_sid=sub.get("accountSid") or sub.get("account_sid"),
        )
        return ParsedTelephonyEvent(
            event_type="start",
            stream_sid=start_data.stream_sid,
            start_data=start_data,
            raw_json=data,
        )

    if event == "media":
        sub = data.get("media", {})
        payload = sub.get("payload", "")
        media_data = MediaEventData(
            stream_sid=stream_sid or "",
            payload_b64=payload,
            timestamp_ms=int(sub.get("timestamp") or 0),
            chunk_index=int(sub.get("chunk") or 0),
        )
        return ParsedTelephonyEvent(
            event_type="media",
            stream_sid=stream_sid,
            media_data=media_data,
            raw_json=data,
        )

    return ParsedTelephonyEvent(
        event_type=event,
        stream_sid=stream_sid,
        raw_json=data,
    )


# ── 5. Outbound Telephony Frame Builders ─────────────────────────────────────


def build_media_message(stream_sid: str, payload_b64: str) -> dict[str, Any]:
    """
    Construct an outbound 'media' WebSocket frame to send TTS audio to the telephony carrier.
    Exotel / Twilio expects base64-encoded 8kHz mu-law audio.
    """
    return {
        "event": "media",
        "streamSid": stream_sid,
        "media": {
            "payload": payload_b64,
        },
    }


def build_clear_message(stream_sid: str) -> dict[str, Any]:
    """
    Construct a 'clear' WebSocket message.
    CRITICAL FOR BARGE-IN: Instructs the telephony carrier (Exotel/Twilio) to IMMEDIATELY
    flush any buffered audio queued for playback so the caller hears silence when they interrupt.
    """
    return {
        "event": "clear",
        "streamSid": stream_sid,
    }


def build_mark_message(stream_sid: str, mark_name: str) -> dict[str, Any]:
    """
    Construct a 'mark' WebSocket message.
    Used to track playback completion of a sentence (telephony echoes back a 'mark' event when heard).
    """
    return {
        "event": "mark",
        "streamSid": stream_sid,
        "mark": {
            "name": mark_name,
        },
    }
