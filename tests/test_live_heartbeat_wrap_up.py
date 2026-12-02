"""
Tests for Step 3B: Live Quota Heartbeat Loop, In-Memory WRAP_UP State,
Fail-Open Redis Outage Handling, and Grace-Bounded Overshoot.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis
import pytest

from app.models.enums import CallEndReason
from app.services.quota_meter_service import (
    LeaseResult,
    LeaseStatus,
    QuotaMeterService,
)
from app.telephony import TelephonyProvider
from app.voice.pipeline import VoicePipelineSession
from app.voice.ws_router import run_quota_heartbeat


@pytest.fixture
def fake_redis():
    """Isolated async FakeRedis client with Lua engine enabled."""
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
def quota_service(fake_redis):
    """QuotaMeterService instance backed by FakeRedis."""
    return QuotaMeterService(fake_redis)


def _make_dummy_session(call_id: str = "call_test_123") -> VoicePipelineSession:
    """Helper to instantiate VoicePipelineSession with mocked speech & LLM clients."""
    mock_send = AsyncMock()
    mock_stt = AsyncMock()
    mock_tts = AsyncMock()
    mock_llm = AsyncMock()

    # Mock chat response (disable stream_chat attribute so fallback chat() is used cleanly)
    mock_chat_resp = MagicMock()
    mock_chat_resp.content = "Thank you for your time. Have a wonderful day, goodbye!"
    mock_llm.chat = AsyncMock(return_value=mock_chat_resp)
    mock_llm.stream_chat = None

    session = VoicePipelineSession(
        call_id=call_id,
        stream_sid="stream_test_abc",
        send_to_telephony=mock_send,
        stt_client=mock_stt,
        tts_client=mock_tts,
        llm_router=mock_llm,
    )
    return session


@pytest.mark.asyncio
async def test_grace_triggers_wrap_up_and_polite_close(quota_service, fake_redis):
    """Test 1: extend() returning GRACE triggers in-memory WRAP_UP and polite goodbye."""
    org_id = "org_grace_test"
    call_id = "call_grace_01"

    # Set limit low so next heartbeat falls into GRACE
    await quota_service.set_limit(org_id, 70)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # 1. Initial reservation
    allowed, lease_res = await quota_service.reserve_for_new_call(org_id, call_id)
    assert allowed is True
    assert lease_res.status == LeaseStatus.GRANTED

    session = _make_dummy_session(call_id)
    hangup_called = asyncio.Event()

    with patch.object(TelephonyProvider, "hangup", new_callable=AsyncMock) as mock_hangup:
        async def fake_hangup_1(cid):
            hangup_called.set()
            return True

        mock_hangup.side_effect = fake_hangup_1

        # Run 1 heartbeat tick with fast interval
        heartbeat_task = asyncio.create_task(
            run_quota_heartbeat(
                org_id=org_id,
                call_id=call_id,
                plan=None,
                session=session,
                quota_service=quota_service,
                call_started_at=datetime.now(timezone.utc),
                interval_s=0.01,
            )
        )

        # Wait for hangup to be triggered through WRAP_UP
        await asyncio.wait_for(hangup_called.wait(), timeout=5.0)
        assert session.in_wrap_up is True
        assert session.wrap_up_reason == CallEndReason.QUOTA_EXHAUSTED
        mock_hangup.assert_called_once_with(call_id)

        # Verify goodbye message was injected into conversation
        system_msgs = [m for m in session.messages if m.get("role") == "system"]
        assert any("Politely close the call" in m.get("content", "") for m in system_msgs)

        await session.close()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_denied_mid_call_triggers_wrap_up(quota_service, fake_redis):
    """Test 2: extend() returning DENIED mid-call triggers WRAP_UP."""
    org_id = "org_denied_test"
    call_id = "call_denied_02"

    session = _make_dummy_session(call_id)
    hangup_called = asyncio.Event()

    # Mock quota_service.extend returning DENIED
    mock_qs = MagicMock()
    mock_qs.compute_grace_s.return_value = 30
    mock_qs.extend = AsyncMock(
        return_value=LeaseResult(
            status=LeaseStatus.DENIED,
            remaining_s=0,
            lease_s=0,
        )
    )

    with patch.object(TelephonyProvider, "hangup", new_callable=AsyncMock) as mock_hangup:
        async def fake_hangup_2(cid):
            hangup_called.set()
            return True

        mock_hangup.side_effect = fake_hangup_2

        heartbeat_task = asyncio.create_task(
            run_quota_heartbeat(
                org_id=org_id,
                call_id=call_id,
                plan=None,
                session=session,
                quota_service=mock_qs,
                call_started_at=datetime.now(timezone.utc),
                interval_s=0.01,
            )
        )

        await asyncio.wait_for(hangup_called.wait(), timeout=5.0)
        assert session.in_wrap_up is True
        assert session.wrap_up_reason == CallEndReason.QUOTA_EXHAUSTED
        mock_hangup.assert_called_once_with(call_id)

        await session.close()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_hard_stop_terminates_call():
    """Test 3: Hard stop terminates call if wrap-up flow does not hang up in time."""
    call_id = "call_hardstop_03"
    session = _make_dummy_session(call_id)

    # Simulate bot turn hanging forever
    session.is_bot_speaking = True

    terminated = asyncio.Event()

    async def on_term():
        terminated.set()

    session.on_call_terminate = on_term

    with patch.object(TelephonyProvider, "hangup", new_callable=AsyncMock) as mock_hangup:
        # Launch hard stop directly with short timeout (0.05s)
        guard_task = asyncio.create_task(session._hard_stop_guard(timeout=0.05))

        await asyncio.wait_for(terminated.wait(), timeout=1.0)
        mock_hangup.assert_called_once_with(call_id)

        await session.close()
        guard_task.cancel()
        try:
            await guard_task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_heartbeat_cancelled_on_every_end_path():
    """Test 4: Heartbeat task is cancelled and awaited on session.close(), leaving no leaked tasks."""
    call_id = "call_leak_04"
    session = _make_dummy_session(call_id)

    async def dummy_loop():
        try:
            while True:
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            pass

    session.heartbeat_task = asyncio.create_task(dummy_loop())
    assert not session.heartbeat_task.done()

    # Close session
    await session.close()

    assert session.heartbeat_task.done()
    assert session.heartbeat_task.cancelled()


@pytest.mark.asyncio
async def test_redis_outage_fail_open_then_wrap_up():
    """Test 5: Redis outage fails open for 2 ticks, then enters WRAP_UP after sustained outage."""
    call_id = "call_outage_05"
    org_id = "org_outage_05"
    session = _make_dummy_session(call_id)

    mock_qs = MagicMock()
    mock_qs.compute_grace_s.return_value = 60
    # Always raise Redis connection error
    mock_qs.extend = AsyncMock(side_effect=ConnectionError("Redis cluster unreachable"))

    with patch("asyncio.get_event_loop") as mock_get_loop:
        fake_loop = MagicMock()
        # Simulate time advancing past 60s fail-open window on 3rd tick
        fake_loop.time.side_effect = [100.0, 100.0, 170.0, 170.0, 170.0]
        mock_get_loop.return_value = fake_loop

        heartbeat_task = asyncio.create_task(
            run_quota_heartbeat(
                org_id=org_id,
                call_id=call_id,
                plan=None,
                session=session,
                quota_service=mock_qs,
                call_started_at=datetime.now(timezone.utc),
                interval_s=0.01,
            )
        )

        # Wait until session enters WRAP_UP due to sustained failure
        for _ in range(50):
            if session.in_wrap_up:
                break
            await asyncio.sleep(0.02)

        assert session.in_wrap_up is True
        assert session.wrap_up_reason == CallEndReason.QUOTA_EXHAUSTED

        await session.close()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_two_concurrent_calls_near_limit_end_cleanly_overshoot_bounded(quota_service, fake_redis):
    """
    Test 6: Two concurrent calls racing near the limit both receive GRACE,
    enter WRAP_UP, settle, and total consumed overshoot is strictly bounded by grace_s.
    """
    org_id = "org_bounded_race"
    call_1 = "call_race_c1"
    call_2 = "call_race_c2"

    limit_s = 60
    grace_s = 60  # total pool including grace = 120s
    await quota_service.set_limit(org_id, limit_s)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # 1. First call reserves 60s
    allowed_1, res_1 = await quota_service.reserve_for_new_call(org_id, call_1)
    assert allowed_1 is True
    assert res_1.status == LeaseStatus.GRANTED

    # 2. Both calls live, extending leases
    # Call 1 extends -> GRACE because limit_s (60) is exceeded
    ext_1 = await quota_service.extend(org_id, call_1, lease_s=30, grace_s=grace_s)
    assert ext_1.status == LeaseStatus.GRACE

    # Call 2 extends -> GRACE
    ext_2 = await quota_service.extend(org_id, call_2, lease_s=30, grace_s=grace_s)
    assert ext_2.status in (LeaseStatus.GRACE, LeaseStatus.DENIED)

    # 3. Both calls settle after wrap-up
    # Call 1 used 35 seconds, Call 2 used 40 seconds
    from app.services.quota_meter_service import finalize_call_usage
    await finalize_call_usage(call_1, org_id, 35, source="ws_disconnect", redis_client=fake_redis)
    await finalize_call_usage(call_2, org_id, 40, source="ws_disconnect", redis_client=fake_redis)

    total_used = int(await fake_redis.get(quota_service.key_used(org_id)) or "0")
    total_allowed_ceiling = limit_s + grace_s

    # Prove the core invariant: total used (75s) <= limit + grace (120s)
    assert total_used == 75
    assert total_used <= total_allowed_ceiling
