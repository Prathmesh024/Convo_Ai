"""Sarvam TTS: audio stays in sentence order, empty/letterless pieces still end the reply."""

import asyncio
import base64
import json

import httpx
import pytest

from app.voice.tts_client import SarvamStreamingTTS, pcm16_to_mulaw


def _client(calls: list[str]) -> httpx.AsyncClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        text = json.loads(request.content)["inputs"][0]
        calls.append(text)
        # The first sentence is the slowest, so without ordering it would play last.
        await asyncio.sleep(0.2 if text.startswith("First") else 0.01)
        pcm = (text[:3].encode() * 200)[:640]
        return httpx.Response(200, json={"audios": [base64.b64encode(pcm).decode()]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _collect(tts: SarvamStreamingTTS, n_final: int = 1) -> list:
    out = []
    async def run():
        async for chunk in tts.audio_chunks():
            out.append(chunk)
            if chunk.is_final:
                return
    await asyncio.wait_for(run(), 2)
    return out


@pytest.mark.asyncio
async def test_sarvam_keeps_sentence_order_and_final_marker() -> None:
    calls: list[str] = []
    tts = SarvamStreamingTTS(api_key="k", model="bulbul:v3", speaker="priya", http_client=_client(calls))
    await tts.connect()
    await tts.stream_text("First sentence.", "ctx", is_final=False)
    await tts.stream_text("Second one.", "ctx", is_final=False)
    await tts.stream_text("400", "ctx", is_final=False)  # no letters: skipped, no HTTP 400
    await tts.stream_text("", "ctx", is_final=True)  # end of reply with nothing left
    chunks = await _collect(tts)
    assert "400" not in calls
    data_chunks = [c for c in chunks if c.data]
    assert data_chunks, "expected audio"
    # The slow first sentence's audio must come before the fast second sentence's audio.
    first_audio = pcm16_to_mulaw((b"Fir" * 200)[:640])
    second_audio = pcm16_to_mulaw((b"Sec" * 200)[:640])
    played = b"".join(c.data for c in data_chunks)
    assert played == first_audio + second_audio
    assert chunks[-1].is_final and chunks[-1].data == b""
    await tts.close()
