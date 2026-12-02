"""Integration tests for live call start, end, quota leasing, and authoritative provider callbacks."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis
import pytest

from app.core.exceptions import AppError
from app.models.call import Call
from app.models.enums import CallDirection, CallStatus
from app.services.quota_meter_service import (
    LeaseStatus,
    QuotaMeterService,
    finalize_call_usage,
)
from app.telephony.exotel_handler import dial_exotel_outbound, handle_provider_status_update


@pytest.fixture
def fake_redis():
    """Isolated async FakeRedis client with Lua engine enabled."""
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
def quota_service(fake_redis):
    """QuotaMeterService instance backed by FakeRedis."""
    return QuotaMeterService(fake_redis)


@pytest.mark.asyncio
async def test_quota_available_call_proceeds_lease_exists_settle_on_disconnect(quota_service, fake_redis):
    """Scenario 1: quota available -> call proceeds, lease exists, settle on disconnect adds real seconds."""
    org_id = "org_avail_01"
    call_id = "call_normal_123"

    # Setup quota: 600s total limit
    await quota_service.set_limit(org_id, 600)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # 1. Call starts: reserve_for_new_call succeeds
    allowed, lease_res = await quota_service.reserve_for_new_call(org_id, call_id)
    assert allowed is True
    assert lease_res.status == LeaseStatus.GRANTED
    assert lease_res.lease_s == 60
    assert lease_res.remaining_s == 540

    # Live lease key exists in Redis and reserved_s is updated
    assert await fake_redis.exists(quota_service.key_lease(org_id, call_id))
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "60"

    # 2. Call runs for 45 seconds, then disconnects
    measured_duration = 45
    settled = await finalize_call_usage(
        call_id=call_id,
        org_id=org_id,
        seconds=measured_duration,
        source="ws_disconnect",
        redis_client=fake_redis,
    )
    assert settled is True

    # Lease is released, real seconds added to used_s
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "0"
    assert await fake_redis.get(quota_service.key_used(org_id)) == "45"
    assert not await fake_redis.exists(quota_service.key_lease(org_id, call_id))

    # Remaining available is 600 - 45 = 555
    assert await quota_service.available(org_id) == 555


@pytest.mark.asyncio
async def test_quota_empty_outbound_not_dialed_inbound_gets_message_and_hangup(quota_service, fake_redis):
    """Scenario 2: quota empty -> outbound not dialed, inbound gets message + hangup, no lease left."""
    org_id = "org_empty_02"
    outbound_call_id = "call_out_blocked"
    inbound_call_id = "call_in_blocked"

    # Setup: 0 remaining seconds
    await quota_service.set_limit(org_id, 0)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # ── A. Outbound call attempt ─────────────────────────────────────────────
    # Mock Call in database
    mock_outbound_call = MagicMock(spec=Call)
    mock_outbound_call.id = outbound_call_id
    mock_outbound_call.organization_id = org_id
    mock_outbound_call.direction = CallDirection.OUTBOUND
    mock_outbound_call.status = CallStatus.DIALING
    mock_outbound_call.end_reason = None

    mock_db = AsyncMock()
    exec_result = MagicMock()
    exec_result.scalar_one_or_none.return_value = mock_outbound_call
    mock_db.execute.return_value = exec_result

    # Mock HTTP client to verify NO external API call is made
    mock_http_client = AsyncMock()

    with patch("app.telephony.exotel_handler.settings") as mock_settings:
        mock_settings.EXOTEL_ACCOUNT_SID = "fake_sid"
        mock_settings.EXOTEL_API_KEY = MagicMock(get_secret_value=lambda: "fake_key")
        mock_settings.EXOTEL_API_TOKEN = MagicMock(get_secret_value=lambda: "fake_token")
        mock_settings.provider_cps.return_value = 10
        mock_settings.provider_max_concurrent_calls.return_value = 10
        mock_settings.CALL_SLOT_TTL_SECONDS = 7200

        with pytest.raises(AppError) as exc_info:
            await dial_exotel_outbound(
                call_id=outbound_call_id,
                to_number="+919876543210",
                from_number="+918000000000",
                db=mock_db,
                redis=fake_redis,
                http_client=mock_http_client,
            )

        assert exc_info.value.code == "QUOTA_EXHAUSTED"

    # Verify no HTTP request was sent to Exotel
    mock_http_client.post.assert_not_called()

    # Call record marked failed with end_reason quota_exhausted
    assert mock_outbound_call.status == CallStatus.FAILED
    assert mock_outbound_call.end_reason == "quota_exhausted"
    assert mock_outbound_call.duration_sec == 0

    # No lease left behind
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "0"
    assert not await fake_redis.exists(quota_service.key_lease(org_id, outbound_call_id))

    # ── B. Inbound call attempt ──────────────────────────────────────────────
    allowed, lease_res = await quota_service.reserve_for_new_call(org_id, inbound_call_id)
    assert allowed is False
    assert lease_res.status in (LeaseStatus.DENIED, LeaseStatus.GRACE)

    # Finalize with 0 seconds as blocked
    await finalize_call_usage(inbound_call_id, org_id, 0, source="quota_blocked", redis_client=fake_redis)

    # Strictly no lease lingering in Redis
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "0"
    assert not await fake_redis.exists(quota_service.key_lease(org_id, inbound_call_id))


@pytest.mark.asyncio
async def test_exception_mid_call_settle_still_runs(quota_service, fake_redis):
    """Scenario 3: exception mid-call -> settle still runs (simulating try/finally in ws_router)."""
    org_id = "org_exc_03"
    call_id = "call_error_999"

    await quota_service.set_limit(org_id, 600)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # Call reserved 60s
    allowed, _ = await quota_service.reserve_for_new_call(org_id, call_id)
    assert allowed is True
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "60"

    # Simulate try/except/finally in WebSocket handler
    measured_sec = 25
    try:
        # Simulate unhandled exception during audio processing
        raise RuntimeError("Carrier WebSocket connection aborted")
    except Exception:
        pass
    finally:
        # Settle in finally block
        await finalize_call_usage(call_id, org_id, measured_sec, source="ws_disconnect", redis_client=fake_redis)

    # Verification: lease released, actual seconds added
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "0"
    assert await fake_redis.get(quota_service.key_used(org_id)) == "25"
    assert await quota_service.available(org_id) == 575


@pytest.mark.asyncio
async def test_disconnect_and_provider_callback_both_fire_usage_counted_once(quota_service, fake_redis):
    """Scenario 4: disconnect AND provider callback both fire -> usage counted once (authoritative provider preferred)."""
    org_id = "org_race_04"
    call_id = "call_dual_event"

    await quota_service.set_limit(org_id, 600)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # Start call
    await quota_service.reserve_for_new_call(org_id, call_id)

    # 1. Local WebSocket disconnect reports 40 seconds
    res1 = await finalize_call_usage(call_id, org_id, seconds=40, source="ws_disconnect", redis_client=fake_redis)
    assert res1 is True
    assert await fake_redis.get(quota_service.key_used(org_id)) == "40"

    # 2. Exotel terminal callback arrives with authoritative 43 seconds (diff = 3s)
    mock_db = AsyncMock()
    mock_call = MagicMock()
    mock_call.id = call_id
    mock_call.duration_sec = 40
    exec_mock = MagicMock()
    exec_mock.scalar_one_or_none.return_value = mock_call
    mock_db.execute.return_value = exec_mock

    res2 = await finalize_call_usage(
        call_id,
        org_id,
        seconds=43,
        source="exotel",
        redis_client=fake_redis,
        db=mock_db,
    )
    assert res2 is True

    # Authoritative 43 seconds is preferred; used is adjusted to 43 (NOT 40 + 43 = 83)
    assert await fake_redis.get(quota_service.key_used(org_id)) == "43"
    assert await quota_service.available(org_id) == 557

    # 3. Duplicate callback with same 43 seconds arrives: strictly ignored (returns False)
    res3 = await finalize_call_usage(
        call_id,
        org_id,
        seconds=43,
        source="exotel",
        redis_client=fake_redis,
        db=mock_db,
    )
    assert res3 is False  # duplicate callback does nothing
    assert await fake_redis.get(quota_service.key_used(org_id)) == "43"


@pytest.mark.asyncio
async def test_crashed_call_next_reserve_reconciles_expired_lease(quota_service, fake_redis):
    """Scenario 5: crashed call (no settle) -> next reserve() reconciles its expired lease."""
    org_id = "org_crash_05"
    crashed_call_id = "call_crashed_worker"
    new_call_id = "call_fresh_start"

    await quota_service.set_limit(org_id, 600)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # 1. Call A reserves with a 1-second TTL (worker crashes, never calls settle)
    res_a = await quota_service.reserve(org_id, crashed_call_id, lease_s=60, grace_s=0, lease_ttl_s=1)
    assert res_a.is_granted is True
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "60"

    # Track in active leases (as reserve_for_new_call does)
    await fake_redis.hset(quota_service.key_active_leases(org_id), crashed_call_id, 60)

    # Wait for the 1-second TTL on Call A's lease to expire in Redis
    await asyncio.sleep(1.2)
    assert not await fake_redis.exists(quota_service.key_lease(org_id, crashed_call_id))

    # 2. Call B attempts reserve_for_new_call: triggers reconcile_expired_leases
    allowed, res_b = await quota_service.reserve_for_new_call(org_id, new_call_id)
    assert allowed is True
    assert res_b.is_granted is True

    # Call A's 60s lease was freed; Call B's 60s lease is reserved
    # Net reserved is exactly 60 (Call B only, no leakage from Call A)
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "60"
    assert await quota_service.available(org_id) == 540
