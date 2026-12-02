"""
Tests for app.voice.tts_client (Cartesia streaming TTS client, G.711 mu-law audio chunking, and cancellation).
"""

import asyncio
import json
import pytest
from app.voice.tts_client import (
    CartesiaStreamingTTS,
    MockStreamingTTS,
    TTSAudioChunk,
    get_tts_client,
    register_tts_provider,
)


def test_cartesia_url_builder() -> None:
    client = CartesiaStreamingTTS(
        api_key="cartesia_test_key",
        model_id="sonic-2",
        voice_id="v_12345",
        sample_rate=8000,
        encoding="pcm_mulaw",
    )
    url = client.build_ws_url()
    assert "wss://api.cartesia.ai/tts/websocket" in url
    assert "api_key=cartesia_test_key" in url
    assert "cartesia_version=2024-06-10" in url
    assert client.sample_rate == 8000
    assert client.encoding == "pcm_mulaw"


@pytest.mark.asyncio
async def test_mock_streaming_tts() -> None:
    client = MockStreamingTTS(chunk_size=160)
    await client.connect()

    # Stream a sentence
    await client.stream_text("Hello, how can I help you?", context_id="ctx_001", is_final=True)
    assert len(client.streamed_texts) == 1
    assert client.streamed_texts[0][0] == "Hello, how can I help you?"
    assert client.streamed_texts[0][1] == "ctx_001"

    # Read the audio chunk
    received_chunks: list[TTSAudioChunk] = []
    async for chunk in client.audio_chunks():
        received_chunks.append(chunk)
        break  # Read one chunk

    assert len(received_chunks) == 1
    assert len(received_chunks[0].data) == 160
    assert received_chunks[0].context_id == "ctx_001"
    assert received_chunks[0].is_final is True

    # Test interruption cancellation
    await client.cancel_context("ctx_001")
    assert "ctx_001" in client.canceled_contexts

    await client.close()


def test_pluggable_tts_registry() -> None:
    class _CustomTTS:
        async def connect(self) -> None:
            pass

        async def stream_text(self, text: str, context_id: str, is_final: bool = True) -> None:
            pass

        async def cancel_context(self, context_id: str) -> None:
            pass

        async def audio_chunks(self):
            yield TTSAudioChunk(data=b"\x00" * 160, context_id="c_1")

        async def close(self) -> None:
            pass

    register_tts_provider("smallest_ai_custom", lambda **_: _CustomTTS())
    instance = get_tts_client("smallest_ai_custom")
    assert isinstance(instance, _CustomTTS)


@pytest.mark.asyncio
async def test_sarvam_streaming_tts() -> None:
    from app.voice.tts_client import SarvamStreamingTTS
    import httpx

    # Create dummy WAV payload with 320 bytes of PCM16
    pcm16_samples = b"\x10\x00" * 160  # 320 bytes of audio
    wav_header = b"RIFF\x24\x01\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x40\x1f\x00\x00\x80\x3e\x00\x00\x02\x00\x10\x00data\x00\x01\x00\x00"
    dummy_wav = wav_header + pcm16_samples
    dummy_b64 = import_base64 = __import__("base64").b64encode(dummy_wav).decode("ascii")

    def mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://api.sarvam.ai/text-to-speech"
        assert request.headers.get("api-subscription-key") == "mock_sarvam_key"
        body = json.loads(request.content)
        assert body["target_language_code"] == "mr-IN"
        assert body["speaker"] == "priya"
        return httpx.Response(200, json={"audios": [dummy_b64]})

    transport = httpx.MockTransport(mock_handler)
    mock_client = httpx.AsyncClient(transport=transport)

    sarvam = SarvamStreamingTTS(
        api_key="mock_sarvam_key",
        language_code="mr-IN",
        speaker="priya",
        http_client=mock_client,
    )
    await sarvam.connect()

    # Stream text and verify mu-law chunk received
    await sarvam.stream_text("नमस्कार, मी व्हॉइस असिस्टंट आहे.", context_id="ctx_mr", is_final=True)

    received: list[TTSAudioChunk] = []
    async for chunk in sarvam.audio_chunks():
        received.append(chunk)
        if chunk.is_final:
            break

    assert len(received) > 0
    assert received[0].context_id == "ctx_mr"
    assert len(received[0].data) > 0
    assert received[-1].is_final is True

    await sarvam.close()
    await mock_client.aclose()
