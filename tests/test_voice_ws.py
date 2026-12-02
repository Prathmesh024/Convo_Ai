"""
Tests for app.voice.ws_router (FastAPI WebSocket route /voice/ws/{call_id}).
"""

import json
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

from app.main import app
from app.models.call import Call
from app.models.enums import CallDirection, CallStatus


class _ScalarResult:
    def __init__(self, val):
        self._val = val

    def scalar_one_or_none(self):
        return self._val

    def scalars(self):
        return self

    def all(self):
        return [self._val] if self._val else []


@pytest.mark.asyncio
async def test_voice_websocket_lifecycle() -> None:
    # 1. Create mock Call record
    call = Call(
        id="call_ws_test_01",
        organization_id="org_test_01",
        agent_id="agent_test_01",
        phone_number_id="pn_test_01",
        direction=CallDirection.INBOUND,
        status=CallStatus.QUEUED,
        from_number="+919876543210",
        to_number="+912240001111",
        started_at=datetime(2026, 10, 8, 12, 0, 0),
    )
    call.agent = None
    call.transcript = None

    db_mock = AsyncMock()
    db_mock.execute = AsyncMock(return_value=_ScalarResult(call))
    db_mock.commit = AsyncMock()
    db_mock.add = AsyncMock()

    class _MockSessionFactory:
        def __call__(self):
            return self

        async def __aenter__(self):
            return db_mock

        async def __aexit__(self, *args):
            pass

    client = TestClient(app)

    with (
        patch("app.voice.ws_router.AsyncSessionLocal", _MockSessionFactory()),
        patch("app.voice.ws_router._save_call_transcript_and_status", new_callable=AsyncMock) as mock_save,
        patch("app.voice.pipeline.get_stt_client") as mock_get_stt,
        patch("app.voice.pipeline.get_tts_client") as mock_get_tts,
    ):
        mock_stt = AsyncMock()
        mock_stt.connect = AsyncMock()
        mock_stt.events = AsyncMock(return_value=_empty_async_iter())
        mock_stt.close = AsyncMock()
        mock_get_stt.return_value = mock_stt

        mock_tts = AsyncMock()
        mock_tts.connect = AsyncMock()
        mock_tts.audio_chunks = AsyncMock(return_value=_empty_async_iter())
        mock_tts.close = AsyncMock()
        mock_get_tts.return_value = mock_tts

        with client.websocket_connect("/voice/ws/call_ws_test_01") as websocket:
            # 1. Send start frame
            websocket.send_text(
                json.dumps(
                    {
                        "event": "start",
                        "streamSid": "stream_test_001",
                        "start": {
                            "callSid": "exo_call_sid_1",
                            "customField": "call_ws_test_01",
                        },
                    }
                )
            )

            # 2. Send media frame
            websocket.send_text(
                json.dumps(
                    {
                        "event": "media",
                        "streamSid": "stream_test_001",
                        "media": {
                            "payload": "AQIDBA==",
                            "timestamp": 100,
                        },
                    }
                )
            )

            # 3. Send stop frame
            websocket.send_text(
                json.dumps(
                    {
                        "event": "stop",
                        "streamSid": "stream_test_001",
                    }
                )
            )

        # Ensure teardown and save called
        mock_save.assert_awaited_once()
        assert mock_save.call_args[0][0] == "call_ws_test_01"


async def _empty_async_iter():
    if False:
        yield None
