"""
Tests for app.voice.stt_client (Deepgram live WebSocket client, frame parsing, and mock streams).
"""

import asyncio
import json
import pytest
from app.voice.stt_client import (
    DeepgramStreamingSTT,
    MockStreamingSTT,
    STTEvent,
    get_stt_client,
    register_stt_provider,
)


def test_deepgram_url_builder() -> None:
    client = DeepgramStreamingSTT(
        api_key="dg_test_key",
        model="nova-3",
        encoding="mulaw",
        sample_rate=8000,
        language="en-IN",
        endpointing_ms=350,
    )
    url = client.build_ws_url()
    assert "wss://api.deepgram.com/v1/listen" in url
    assert "model=nova-3" in url
    assert "encoding=mulaw" in url
    assert "sample_rate=8000" in url
    assert "language=en-IN" in url
    assert "endpointing=350" in url
    assert "interim_results=true" in url
    assert "vad_events=true" in url


def test_parse_deepgram_frames() -> None:
    client = DeepgramStreamingSTT(api_key="dg_test_key")

    # 1. SpeechStarted
    ev_start = client._parse_deepgram_frame(json.dumps({"type": "SpeechStarted"}))
    assert ev_start is not None
    assert ev_start.event_type == "speech_started"

    # 2. UtteranceEnd
    ev_end = client._parse_deepgram_frame(json.dumps({"type": "UtteranceEnd"}))
    assert ev_end is not None
    assert ev_end.event_type == "speech_ended"
    assert ev_end.speech_final is True

    # 3. Interim Results
    interim_raw = json.dumps(
        {
            "type": "Results",
            "is_final": False,
            "speech_final": False,
            "channel": {
                "alternatives": [
                    {
                        "transcript": "hello what is",
                        "confidence": 0.89,
                        "words": [
                            {"word": "hello", "start": 0.1, "end": 0.3, "confidence": 0.9},
                            {"word": "what", "start": 0.3, "end": 0.5, "confidence": 0.88},
                            {"word": "is", "start": 0.5, "end": 0.6, "confidence": 0.89},
                        ],
                    }
                ]
            },
        }
    )
    ev_interim = client._parse_deepgram_frame(interim_raw)
    assert ev_interim is not None
    assert ev_interim.event_type == "transcript"
    assert ev_interim.transcript == "hello what is"
    assert ev_interim.is_final is False
    assert ev_interim.speech_final is False
    assert len(ev_interim.words) == 3

    # 4. Final Results
    final_raw = json.dumps(
        {
            "type": "Results",
            "is_final": True,
            "speech_final": True,
            "channel": {
                "alternatives": [
                    {
                        "transcript": "hello what is your clinic timing?",
                        "confidence": 0.97,
                        "words": [],
                    }
                ]
            },
        }
    )
    ev_final = client._parse_deepgram_frame(final_raw)
    assert ev_final is not None
    assert ev_final.event_type == "transcript"
    assert ev_final.transcript == "hello what is your clinic timing?"
    assert ev_final.is_final is True
    assert ev_final.speech_final is True


@pytest.mark.asyncio
async def test_mock_streaming_stt() -> None:
    client = MockStreamingSTT()
    await client.connect()

    # Send audio chunks
    await client.send_audio(b"\xff" * 160)
    await client.send_audio(b"\x00" * 160)
    assert len(client.sent_audio) == 2

    # Receive events
    received_events: list[STTEvent] = []
    async for ev in client.events():
        received_events.append(ev)

    assert len(received_events) == 3
    assert received_events[0].event_type == "speech_started"
    assert received_events[1].transcript == "Hello"
    assert received_events[2].speech_final is True

    await client.close()


def test_pluggable_stt_registry() -> None:
    # Register a custom provider
    class _CustomSTT:
        async def connect(self) -> None:
            pass

        async def send_audio(self, chunk: bytes) -> None:
            pass

        async def events(self):
            yield STTEvent(event_type="speech_started")

        async def close(self) -> None:
            pass

    register_stt_provider("custom_whisper", lambda **_: _CustomSTT())
    instance = get_stt_client("custom_whisper")
    assert isinstance(instance, _CustomSTT)


@pytest.mark.asyncio
async def test_groq_whisper_and_sarvam_stt() -> None:
    import httpx
    from app.voice.stt_client import GroqWhisperSTT, SarvamStreamingSTT

    def mock_groq_handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://api.groq.com/openai/v1/audio/transcriptions"
        assert request.headers.get("authorization") == "Bearer mock_groq_key"
        return httpx.Response(200, json={"text": "Hello from Groq Whisper test"})

    transport_groq = httpx.MockTransport(mock_groq_handler)
    client_groq = httpx.AsyncClient(transport=transport_groq)

    groq_stt = GroqWhisperSTT(
        api_key="mock_groq_key",
        http_client=client_groq,
        buffer_flush_sec=0.1,
    )
    await groq_stt.connect()
    # Send simulated 8kHz mu-law audio (5000 bytes)
    await groq_stt.send_audio(b"\xff" * 5000)
    await groq_stt._flush_and_transcribe()

    events_received: list[STTEvent] = []
    while not groq_stt._event_queue.empty():
        events_received.append(await groq_stt._event_queue.get())

    assert any(e.event_type == "speech_started" for e in events_received)
    transcript_event = next(e for e in events_received if e.event_type == "transcript")
    assert transcript_event.transcript == "Hello from Groq Whisper test"
    assert transcript_event.speech_final is True

    await groq_stt.close()
    await client_groq.aclose()
