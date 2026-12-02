"""Audio processing utilities for telephony WebSocket streams.

Handles:
- Base64 encoding and decoding
- μ-law (PCMU / G.711u, 8kHz 8-bit) ↔ Linear PCM (16-bit)
- Resampling (e.g. 8kHz ↔ 16kHz or 24kHz ↔ 8kHz)
- Exotel media protocol frame builders (media, clear, mark)
"""

import base64
import json
from typing import Any, Dict, Optional, Tuple

from app.voice.protocol import (
    mulaw_to_pcm16,
    pcm16_to_mulaw,
    resample_pcm16_8k_to_16k,
    resample_pcm16_16k_to_8k,
)


def ulaw_to_pcm16(ulaw_bytes: bytes) -> bytes:
    """Convert 8-bit μ-law (G.711u) audio bytes to 16-bit linear PCM.
    
    Args:
        ulaw_bytes: Raw 8-bit μ-law audio data.
        
    Returns:
        16-bit linear PCM audio bytes (2 bytes per sample).
    """
    if not ulaw_bytes:
        return b""
    return mulaw_to_pcm16(ulaw_bytes)


def pcm16_to_ulaw(pcm_bytes: bytes) -> bytes:
    """Convert 16-bit linear PCM audio bytes to 8-bit μ-law (G.711u).
    
    Args:
        pcm_bytes: 16-bit linear PCM audio bytes.
        
    Returns:
        8-bit μ-law audio bytes (1 byte per sample).
    """
    if not pcm_bytes:
        return b""
    return pcm16_to_mulaw(pcm_bytes)


def decode_b64_ulaw_to_pcm16(b64_payload: str) -> bytes:
    """Decode a base64-encoded μ-law frame from Exotel into 16-bit linear PCM.
    
    Args:
        b64_payload: Base64 string from Exotel media event.
        
    Returns:
        16-bit linear PCM bytes.
    """
    if not b64_payload:
        return b""
    ulaw_bytes = base64.b64decode(b64_payload)
    return ulaw_to_pcm16(ulaw_bytes)


def encode_pcm16_to_b64_ulaw(pcm_bytes: bytes) -> str:
    """Convert 16-bit linear PCM audio to μ-law and encode as a base64 string.
    
    Args:
        pcm_bytes: 16-bit linear PCM audio bytes.
        
    Returns:
        Base64 ASCII string ready to send to Exotel.
    """
    if not pcm_bytes:
        return ""
    ulaw_bytes = pcm16_to_ulaw(pcm_bytes)
    return base64.b64encode(ulaw_bytes).decode("ascii")


def resample_pcm16(
    pcm_bytes: bytes,
    in_rate: int = 8000,
    out_rate: int = 16000,
    channels: int = 1,
    state: Optional[Tuple[Any, ...]] = None,
) -> Tuple[bytes, Optional[Tuple[Any, ...]]]:
    """Resample 16-bit linear PCM audio between different sample rates.
    
    Args:
        pcm_bytes: 16-bit linear PCM audio data.
        in_rate: Input sample rate in Hz (e.g. 8000, 16000, 24000).
        out_rate: Output sample rate in Hz.
        channels: Audio channels (1 = mono, 2 = stereo). Default 1.
        state: Optional filter state tuple from previous call for continuous streaming.
        
    Returns:
        Tuple of (resampled_bytes, new_state).
    """
    if not pcm_bytes or in_rate == out_rate:
        return pcm_bytes, state
    if in_rate == 8000 and out_rate == 16000:
        return resample_pcm16_8k_to_16k(pcm_bytes), state
    if in_rate == 16000 and out_rate == 8000:
        return resample_pcm16_16k_to_8k(pcm_bytes), state
    return pcm_bytes, state


# ─────────────────────────────────────────────────────────────────────────────
# Exotel Frame Builders
# ─────────────────────────────────────────────────────────────────────────────

def build_exotel_media_event(stream_sid: str, b64_payload: str) -> Dict[str, Any]:
    """Create an outbound 'media' WebSocket event for Exotel.
    
    Exotel expects:
    {
        "event": "media",
        "stream_sid": "...",
        "media": {
            "payload": "<base64 μ-law audio>"
        }
    }
    """
    return {
        "event": "media",
        "stream_sid": stream_sid,
        "media": {
            "payload": b64_payload,
        },
    }


def build_exotel_clear_event(stream_sid: str) -> Dict[str, Any]:
    """Create a 'clear' WebSocket event to purge Exotel's playback buffer.
    
    Used for interruption / barge-in: when the user starts speaking while
    the AI is playing audio, sending this immediately halts caller playback.
    """
    return {
        "event": "clear",
        "stream_sid": stream_sid,
    }


def build_exotel_mark_event(stream_sid: str, mark_name: str) -> Dict[str, Any]:
    """Create a 'mark' event to track when Exotel finishes playing a chunk.
    
    Exotel will send back a 'mark' event when it finishes playing all audio
    prior to this marker, enabling accurate end-of-speech synchronization.
    """
    return {
        "event": "mark",
        "stream_sid": stream_sid,
        "mark": {
            "name": mark_name,
        },
    }
