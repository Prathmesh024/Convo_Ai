import base64
import pytest
from app.voice.audio_utils import (
    ulaw_to_pcm16,
    pcm16_to_ulaw,
    decode_b64_ulaw_to_pcm16,
    encode_pcm16_to_b64_ulaw,
    resample_pcm16,
    build_exotel_media_event,
    build_exotel_clear_event,
    build_exotel_mark_event,
)


def test_ulaw_pcm_roundtrip():
    # 16-bit PCM: 2 bytes per sample (e.g. 100 samples = 200 bytes)
    # Using a simple sine wave / byte pattern
    original_pcm = bytes([i % 256 for i in range(320)])  # 160 samples (20ms at 8kHz)
    
    # PCM -> ulaw (compressed to 1 byte per sample = 160 bytes)
    ulaw = pcm16_to_ulaw(original_pcm)
    assert len(ulaw) == 160
    
    # ulaw -> PCM (decompressed back to 320 bytes)
    recovered_pcm = ulaw_to_pcm16(ulaw)
    assert len(recovered_pcm) == len(original_pcm)


def test_base64_exotel_roundtrip():
    pcm_data = bytes([10, 20, 30, 40] * 40)  # 160 bytes
    b64 = encode_pcm16_to_b64_ulaw(pcm_data)
    assert isinstance(b64, str)
    
    # Decode back
    pcm_out = decode_b64_ulaw_to_pcm16(b64)
    assert len(pcm_out) == len(pcm_data)


def test_resample_pcm16():
    # 8000 Hz, 80 samples = 160 bytes (10ms)
    pcm_8k = bytes([128] * 160)
    # Resample 8kHz -> 16kHz roughly doubles the bytes (allowing for DSP filter transient)
    pcm_16k, _state = resample_pcm16(pcm_8k, in_rate=8000, out_rate=16000)
    assert abs(len(pcm_16k) - 320) <= 4


def test_exotel_event_builders():
    media_ev = build_exotel_media_event("stream_123", "aGVsbG8=")
    assert media_ev["event"] == "media"
    assert media_ev["stream_sid"] == "stream_123"
    assert media_ev["media"]["payload"] == "aGVsbG8="

    clear_ev = build_exotel_clear_event("stream_123")
    assert clear_ev["event"] == "clear"
    assert clear_ev["stream_sid"] == "stream_123"

    mark_ev = build_exotel_mark_event("stream_123", "mark_end_turn_1")
    assert mark_ev["event"] == "mark"
    assert mark_ev["mark"]["name"] == "mark_end_turn_1"
