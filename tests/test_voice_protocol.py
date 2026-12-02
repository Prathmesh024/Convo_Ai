"""
Tests for app.voice.protocol (ITU-T G.711 mu-law, sample conversion, and telephony WebSocket framing).
"""

import json
from app.voice.protocol import (
    audio_duration_ms,
    base64_to_bytes,
    build_clear_message,
    build_mark_message,
    build_media_message,
    bytes_to_base64,
    mulaw_to_pcm16,
    parse_telephony_event,
    pcm16_to_mulaw,
    resample_pcm16_16k_to_8k,
    resample_pcm16_8k_to_16k,
)


def test_mulaw_and_pcm16_round_trip() -> None:
    # 160 samples (20ms @ 8kHz) of a 440Hz tone simulation
    original_mulaw = bytes([i % 256 for i in range(160)])
    pcm16 = mulaw_to_pcm16(original_mulaw)
    assert len(pcm16) == 320  # 160 samples * 2 bytes/sample

    # Convert back to mu-law
    recovered_mulaw = pcm16_to_mulaw(pcm16)
    assert len(recovered_mulaw) == 160

    # Test duration
    dur_ms = audio_duration_ms(len(original_mulaw), sample_rate=8000, bytes_per_sample=1)
    assert round(dur_ms) == 20  # 160 bytes @ 8kHz mono = 20.0 ms


def test_pcm16_resampling() -> None:
    # 80 samples @ 8kHz (160 bytes)
    pcm_8k = bytes([10, 0] * 80)
    # Upsample to 16kHz -> should have 160 samples (320 bytes)
    pcm_16k = resample_pcm16_8k_to_16k(pcm_8k)
    assert len(pcm_16k) == 320

    # Downsample back to 8kHz -> should have 80 samples (160 bytes)
    pcm_back_8k = resample_pcm16_16k_to_8k(pcm_16k)
    assert len(pcm_back_8k) == 160


def test_base64_utilities() -> None:
    sample = b"hello telephony audio"
    b64 = bytes_to_base64(sample)
    assert isinstance(b64, str)
    recovered = base64_to_bytes(b64)
    assert recovered == sample


def test_parse_telephony_events() -> None:
    # 1. Start event
    start_payload = json.dumps(
        {
            "event": "start",
            "streamSid": "stream_abc_123",
            "start": {
                "callSid": "call_sid_999",
                "customField": "cuid_call_001",
                "from": "+919876543210",
                "to": "+912240001111",
            },
        }
    )
    parsed_start = parse_telephony_event(start_payload)
    assert parsed_start.event_type == "start"
    assert parsed_start.stream_sid == "stream_abc_123"
    assert parsed_start.start_data is not None
    assert parsed_start.start_data.call_sid == "call_sid_999"
    assert parsed_start.start_data.custom_field == "cuid_call_001"
    assert parsed_start.start_data.from_number == "+919876543210"

    # 2. Media event
    media_payload = json.dumps(
        {
            "event": "media",
            "streamSid": "stream_abc_123",
            "media": {
                "payload": "AQIDBA==",
                "timestamp": 120,
                "chunk": 4,
            },
        }
    )
    parsed_media = parse_telephony_event(media_payload)
    assert parsed_media.event_type == "media"
    assert parsed_media.media_data is not None
    assert parsed_media.media_data.payload_b64 == "AQIDBA=="
    assert parsed_media.media_data.timestamp_ms == 120
    assert parsed_media.media_data.chunk_index == 4

    # 3. Stop event
    stop_payload = json.dumps({"event": "stop", "streamSid": "stream_abc_123"})
    parsed_stop = parse_telephony_event(stop_payload)
    assert parsed_stop.event_type == "stop"


def test_outbound_telephony_builders() -> None:
    # Media builder
    msg = build_media_message("stream_1", "QUJDRA==")
    assert msg["event"] == "media"
    assert msg["streamSid"] == "stream_1"
    assert msg["media"]["payload"] == "QUJDRA=="

    # Clear builder (Barge-in)
    clear_msg = build_clear_message("stream_1")
    assert clear_msg["event"] == "clear"
    assert clear_msg["streamSid"] == "stream_1"

    # Mark builder
    mark_msg = build_mark_message("stream_1", "sentence_end_1")
    assert mark_msg["event"] == "mark"
    assert mark_msg["streamSid"] == "stream_1"
    assert mark_msg["mark"]["name"] == "sentence_end_1"
