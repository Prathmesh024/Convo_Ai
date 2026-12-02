"""
Tests for app.voice.pipeline (VoicePipelineSession orchestration, sentence streaming, and real-time barge-in).
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock
import pytest

from app.ai.types import LLMResponse, LLMUsage
from app.voice.pipeline import VoicePipelineSession
from app.voice.protocol import base64_to_bytes
from app.voice.stt_client import MockStreamingSTT, STTEvent
from app.voice.tts_client import MockStreamingTTS


@pytest.mark.asyncio
async def test_voice_pipeline_session_turn_and_audio_streaming() -> None:
    sent_telephony_frames: list[dict] = []

    async def mock_send_telephony(msg: dict) -> None:
        sent_telephony_frames.append(msg)

    # 1. Prepare Mock STT with an utterance
    mock_stt = MockStreamingSTT(
        predefined_events=[
            STTEvent(event_type="transcript", transcript="What are your timings?", is_final=True, speech_final=True),
        ]
    )
    mock_tts = MockStreamingTTS(chunk_size=160)

    # 2. Prepare Mock LLM Router
    mock_llm_router = MagicMock()
    mock_llm_router.chat = AsyncMock(
        return_value=LLMResponse(
            content="We are open Monday to Saturday from 9 AM to 7 PM. Sunday is closed.",
            provider="gemini",
            model="gemini-2.5-flash",
            usage=LLMUsage(prompt_tokens=10, completion_tokens=15, total_tokens=25),
        )
    )

    session = VoicePipelineSession(
        call_id="call_test_123",
        stream_sid="stream_sid_999",
        send_to_telephony=mock_send_telephony,
        system_prompt="You are a helpful clinic agent.",
        stt_client=mock_stt,
        tts_client=mock_tts,
        llm_router=mock_llm_router,
    )

    await session.start()

    # Let the background loop process the STT event and LLM generation
    await asyncio.sleep(0.1)

    # Verify conversation history updated
    assert len(session.messages) == 3
    assert session.messages[0]["role"] == "system"
    assert session.messages[1]["content"] == "What are your timings?"
    assert session.messages[2]["role"] == "assistant"
    assert "9 AM to 7 PM" in session.messages[2]["content"]

    # Verify sentences were streamed to TTS
    assert len(mock_tts.streamed_texts) >= 1

    # Verify telephony frames sent (audio chunks forwarded to Exotel)
    media_frames = [f for f in sent_telephony_frames if f.get("event") == "media"]
    assert len(media_frames) >= 1
    assert media_frames[0]["streamSid"] == "stream_sid_999"

    raw_audio = base64_to_bytes(media_frames[0]["media"]["payload"])
    assert len(raw_audio) == 160

    await session.close()


@pytest.mark.asyncio
async def test_voice_pipeline_barge_in_interruption() -> None:
    sent_telephony_frames: list[dict] = []

    async def mock_send_telephony(msg: dict) -> None:
        sent_telephony_frames.append(msg)

    # Caller's first words arrive while the bot is speaking. (A bare speech_started VAD
    # event no longer interrupts: it also fires on background noise.)
    mock_stt = MockStreamingSTT(
        predefined_events=[
            STTEvent(event_type="speech_started"),
            STTEvent(event_type="transcript", transcript="Wait", is_final=False),
        ]
    )
    mock_tts = MockStreamingTTS(chunk_size=160)

    session = VoicePipelineSession(
        call_id="call_barge_in_123",
        stream_sid="stream_barge_999",
        send_to_telephony=mock_send_telephony,
        stt_client=mock_stt,
        tts_client=mock_tts,
    )

    # Simulate bot is currently speaking
    session.is_bot_speaking = True
    session._current_context_id = "ctx_speaking_now"

    await session.start()
    await asyncio.sleep(0.05)

    # 1. Telephony buffer must be cleared immediately with `clear` event
    clear_frames = [f for f in sent_telephony_frames if f.get("event") == "clear"]
    assert len(clear_frames) == 1
    assert clear_frames[0]["streamSid"] == "stream_barge_999"

    # 2. TTS engine must receive cancellation
    assert "ctx_speaking_now" in mock_tts.canceled_contexts

    # 3. is_bot_speaking flag reset
    assert session.is_bot_speaking is False

    await session.close()


@pytest.mark.asyncio
async def test_voice_pipeline_sentence_streaming_realtime() -> None:
    sent_telephony_frames: list[dict] = []

    async def mock_send_telephony(msg: dict) -> None:
        sent_telephony_frames.append(msg)

    mock_stt = MockStreamingSTT(
        predefined_events=[
            STTEvent(event_type="transcript", transcript="Tell me about your services.", is_final=True, speech_final=True),
        ]
    )
    mock_tts = MockStreamingTTS(chunk_size=160)

    # Mock streaming router that yields tokens sequentially
    async def fake_stream_chat(messages, **kwargs):
        tokens = [
            "Hello! ",
            "How ",
            "can ",
            "I ",
            "help ",
            "you ",
            "today? ",
            "We ",
            "offer ",
            "general ",
            "consultations.",
        ]
        for t in tokens:
            yield t

    mock_llm_router = MagicMock()
    mock_llm_router.stream_chat = fake_stream_chat

    session = VoicePipelineSession(
        call_id="call_stream_test_456",
        stream_sid="stream_stream_456",
        send_to_telephony=mock_send_telephony,
        stt_client=mock_stt,
        tts_client=mock_tts,
        llm_router=mock_llm_router,
    )

    await session.start()
    await asyncio.sleep(0.1)

    # Verify conversation history updated with full response
    assert len(session.messages) == 3
    assert session.messages[1]["content"] == "Tell me about your services."
    full_text = session.messages[2]["content"]
    assert "Hello!" in full_text
    assert "How can I help you today?" in full_text
    assert "general consultations." in full_text

    # Verify sentences were received by TTS in streaming chunks!
    texts_sent_to_tts = [item[0] for item in mock_tts.streamed_texts if item[0]]
    assert "Hello!" in texts_sent_to_tts
    assert "How can I help you today?" in texts_sent_to_tts
    assert "We offer general consultations." in texts_sent_to_tts

    # Verify telephony frames sent (audio chunks forwarded to Exotel)
    media_frames = [f for f in sent_telephony_frames if f.get("event") == "media"]
    assert len(media_frames) >= 1

    await session.close()



@pytest.mark.asyncio
async def test_voice_pipeline_noise_vad_does_not_interrupt() -> None:
    sent: list[dict] = []

    async def send(msg: dict) -> None:
        sent.append(msg)

    mock_stt = MockStreamingSTT(predefined_events=[STTEvent(event_type="speech_started")])
    mock_tts = MockStreamingTTS(chunk_size=160)
    session = VoicePipelineSession(
        call_id="c", stream_sid="s", send_to_telephony=send, stt_client=mock_stt, tts_client=mock_tts
    )
    session.is_bot_speaking = True
    session._current_context_id = "ctx_speaking_now"
    await session.start()
    await asyncio.sleep(0.05)
    assert not [f for f in sent if f.get("event") == "clear"]
    assert "ctx_speaking_now" not in mock_tts.canceled_contexts
    await session.close()


@pytest.mark.asyncio
async def test_voice_pipeline_joins_final_text_when_end_marker_is_empty() -> None:
    """Deepgram often sends the words on is_final and an empty speech_final afterwards."""
    async def send(msg: dict) -> None:
        pass

    mock_stt = MockStreamingSTT(
        predefined_events=[
            STTEvent(event_type="transcript", transcript="Yes.", is_final=False),
            STTEvent(event_type="transcript", transcript="Yes. This is me.", is_final=True),
            STTEvent(event_type="transcript", transcript="", is_final=False, speech_final=True),
        ]
    )
    session = VoicePipelineSession(
        call_id="c", stream_sid="s", send_to_telephony=send,
        stt_client=mock_stt, tts_client=MockStreamingTTS(chunk_size=160),
    )
    session._generate_reply_turn = AsyncMock()  # type: ignore[method-assign]
    await session.start()
    await asyncio.sleep(0.05)
    assert {"role": "user", "content": "Yes. This is me."} in session.messages
    await session.close()


def test_sentence_split_keeps_numbers_whole() -> None:
    from app.voice.pipeline import extract_next_sentence

    buf = "I am confirming that you will be paying your EMI of Rs 8,"
    sentence, rest = extract_next_sentence(buf + "400 on the 25th, and I will send a link")
    assert sentence is not None and "8,400" in sentence
    # A trailing "8," must wait for the rest of the number, not be sent on its own.
    sentence, rest = extract_next_sentence("one two three four five six seven eight nine ten eleven twelve thirteen 8,")
    assert sentence is None
