"""Unit and integration tests for QuotaMeterService with Redis Lua scripts."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest

from app.core.exceptions import AppError
from app.models.enums import CallStatus, MinuteGrantStatus
from app.services.plan_limit_service import PlanLimitError, PlanLimitService
from app.services.quota_meter_service import (
    LeaseResult,
    LeaseStatus,
    QuotaMeterService,
    compute_grace_s,
)


@pytest.fixture
def fake_redis():
    """Isolated async FakeRedis client with Lua support enabled via lupa."""
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
def quota_service(fake_redis):
    """QuotaMeterService instance backed by FakeRedis."""
    return QuotaMeterService(fake_redis)


@pytest.mark.asyncio
async def test_reserve_extend_settle_single_call_numbers_add_up(quota_service, fake_redis):
    """Case 1: reserve, extend, settle for a single call; numbers add up exactly."""
    org_id = "org_test_01"
    call_id = "call_abc_123"

    # Seed quota: limit = 600s (10 min), used = 0s
    await quota_service.set_limit(org_id, 600)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # Initial availability
    assert await quota_service.available(org_id) == 600

    # 1. Reserve 60 seconds
    res1 = await quota_service.reserve(org_id, call_id, lease_s=60, grace_s=180)
    assert res1.is_granted is True
    assert res1.status == LeaseStatus.GRANTED
    assert res1.lease_s == 60
    assert res1.remaining_s == 540
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "60"
    assert await quota_service.available(org_id) == 540

    # 2. Extend by 60 seconds (call is at 2nd minute)
    res2 = await quota_service.extend(org_id, call_id, lease_s=60, grace_s=180)
    assert res2.is_granted is True
    assert res2.lease_s == 120  # total leased for this call
    assert res2.remaining_s == 480
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "120"
    assert await quota_service.available(org_id) == 480

    # 3. Settle call with actual duration of 105 seconds
    settled = await quota_service.settle(org_id, call_id, actual_seconds=105)
    assert settled is True

    # Reserved pool released back to 0; used pool holds 105s
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "0"
    assert await fake_redis.get(quota_service.key_used(org_id)) == "105"
    assert not await fake_redis.exists(quota_service.key_lease(org_id, call_id))

    # Remaining available: 600 - 105 = 495
    assert await quota_service.available(org_id) == 495


@pytest.mark.asyncio
async def test_five_concurrent_reserves_racing_for_last_two_minutes(quota_service, fake_redis):
    """Case 2: 5 concurrent reserves racing for the last 2 minutes: total reserved never exceeds limit + grace."""
    org_id = "org_race_02"
    # Limit is 120s (2 minutes), grace is 180s (3 minutes). Total pool + grace = 300s.
    await quota_service.set_limit(org_id, 120)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # 5 concurrent calls race to reserve 60 seconds each
    tasks = [
        quota_service.reserve(org_id, f"race_call_{i}", lease_s=60, grace_s=180)
        for i in range(5)
    ]
    results: list[LeaseResult] = await asyncio.gather(*tasks)

    # Total reserved across all 5 must be 300s (exactly 120 limit + 180 grace)
    cur_reserved = int(await fake_redis.get(quota_service.key_reserved(org_id)))
    assert cur_reserved == 300

    granted_count = sum(1 for r in results if r.status == LeaseStatus.GRANTED)
    grace_count = sum(1 for r in results if r.status == LeaseStatus.GRACE)
    denied_count = sum(1 for r in results if r.status == LeaseStatus.DENIED)

    # Exactly 2 fit into the 120s limit, remaining 3 enter bounded grace
    assert granted_count == 2
    assert grace_count == 3
    assert denied_count == 0

    # Attempt a 6th call: must be strictly DENIED because grace is fully spent
    res6 = await quota_service.reserve(org_id, "race_call_6", lease_s=60, grace_s=180)
    assert res6.is_denied is True
    assert res6.status == LeaseStatus.DENIED
    assert res6.lease_s == 0

    # Total reserved still strictly 300s (limit + grace cap never breached)
    assert int(await fake_redis.get(quota_service.key_reserved(org_id))) == 300


@pytest.mark.asyncio
async def test_grace_path_returns_grace_then_denied(quota_service, fake_redis):
    """Case 3: grace path returns GRACE, then DENIED once grace is spent."""
    org_id = "org_grace_03"
    # Limit = 60s, Grace = 60s
    await quota_service.set_limit(org_id, 60)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # Call 1: consumes the 60s regular limit
    r1 = await quota_service.reserve(org_id, "call_1", lease_s=60, grace_s=60)
    assert r1.status == LeaseStatus.GRANTED
    assert r1.remaining_s == 0
    assert r1.should_wrap_up is False

    # Call 2: regular limit is 0, enters GRACE (spends the 60s grace allowance)
    r2 = await quota_service.reserve(org_id, "call_2", lease_s=60, grace_s=60)
    assert r2.status == LeaseStatus.GRACE
    assert r2.remaining_s == -60
    assert r2.should_wrap_up is True

    # Call 3: grace is completely exhausted -> DENIED
    r3 = await quota_service.reserve(org_id, "call_3", lease_s=60, grace_s=60)
    assert r3.status == LeaseStatus.DENIED
    assert r3.is_denied is True
    assert r3.lease_s == 0


@pytest.mark.asyncio
async def test_lease_ttl_expiry_frees_reservation(quota_service, fake_redis):
    """Case 4: lease TTL expiry frees the reservation."""
    org_id = "org_ttl_04"
    call_id = "call_abandoned"

    await quota_service.set_limit(org_id, 600)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # Reserve with a 1-second TTL (simulates worker crashing without settling)
    res = await quota_service.reserve(org_id, call_id, lease_s=60, grace_s=0, lease_ttl_s=1)
    assert res.is_granted is True
    assert await quota_service.available(org_id) == 540
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "60"

    # Wait for the 1-second TTL to expire in Redis
    await asyncio.sleep(1.2)

    # Verify that the lease key has expired
    assert not await fake_redis.exists(quota_service.key_lease(org_id, call_id))

    # Calling available() triggers reconciliation of expired leases
    available_s = await quota_service.available(org_id)
    assert available_s == 600
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "0"


@pytest.mark.asyncio
async def test_settle_called_twice_does_not_double_count(quota_service, fake_redis):
    """Case 5: settle called twice does not double count (idempotency)."""
    org_id = "org_idem_05"
    call_id = "call_double_settle"

    await quota_service.set_limit(org_id, 600)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    await quota_service.reserve(org_id, call_id, lease_s=60, grace_s=0)

    # First settle: 45 seconds used
    first = await quota_service.settle(org_id, call_id, actual_seconds=45)
    assert first is True
    assert await fake_redis.get(quota_service.key_used(org_id)) == "45"
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "0"

    # Second settle (duplicate webhook or retry): must be ignored
    second = await quota_service.settle(org_id, call_id, actual_seconds=45)
    assert second is False
    # used_s remains 45, NOT 90
    assert await fake_redis.get(quota_service.key_used(org_id)) == "45"
    assert await quota_service.available(org_id) == 555


@pytest.mark.asyncio
async def test_reserve_called_twice_same_call_id_does_not_double_reserve(quota_service, fake_redis):
    """Case 6: reserve called twice for the same call_id does not double reserve."""
    org_id = "org_dup_06"
    call_id = "call_double_reserve"

    await quota_service.set_limit(org_id, 600)
    await fake_redis.set(quota_service.key_used(org_id), 0)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    # First reserve
    res1 = await quota_service.reserve(org_id, call_id, lease_s=60, grace_s=60)
    assert res1.is_granted is True
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "60"

    # Second reserve for the same call_id (e.g. network retry)
    res2 = await quota_service.reserve(org_id, call_id, lease_s=60, grace_s=60)
    assert res2.is_granted is True
    assert res2.lease_s == 60
    # Reserved counter is still 60, NOT 120
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "60"


@pytest.mark.asyncio
async def test_cold_start_triggers_rebuild_from_db(quota_service, fake_redis):
    """Case 7: cold start triggers rebuild_from_db."""
    org_id = "org_cold_07"
    call_id = "call_first_after_boot"

    # Clean redis state: no keys exist for this org
    assert not await fake_redis.exists(quota_service.key_limit(org_id))

    # Mock AsyncSession to simulate DB load
    mock_db = AsyncMock()

    # Mock subscription with Starter plan (1,500 min = 90,000s)
    mock_plan = MagicMock()
    mock_plan.max_minutes_per_month = 1500
    mock_sub = MagicMock()
    mock_sub.plan = mock_plan

    # Mock queries: 1. Subscription query, 2. MinuteGrants query, 3. Calls sum query
    sub_scalar = MagicMock()
    sub_scalar.scalar_one_or_none.return_value = mock_sub

    grants_scalar = MagicMock()
    grants_scalar.scalars.return_value.all.return_value = []

    calls_scalar = MagicMock()
    calls_scalar.scalar_one.return_value = 120  # 120s already used this month

    mock_db.execute.side_effect = [sub_scalar, grants_scalar, calls_scalar]

    # Reserve passing db session: cold start triggers rebuild
    res = await quota_service.reserve(org_id, call_id, lease_s=60, grace_s=0, db=mock_db)

    assert res.is_granted is True
    assert await fake_redis.get(quota_service.key_limit(org_id)) == "90000"
    assert await fake_redis.get(quota_service.key_used(org_id)) == "120"
    assert await fake_redis.get(quota_service.key_reserved(org_id)) == "60"
    # Net remaining: 90000 - 120 - 60 = 89820
    assert res.remaining_s == 89820


@pytest.mark.asyncio
async def test_increase_limit_raises_available_immediately(quota_service, fake_redis):
    """Case 8: increase_limit raises available() immediately."""
    org_id = "org_addon_08"

    # Org is at limit: limit = 600, used = 600 -> available = 0
    await quota_service.set_limit(org_id, 600)
    await fake_redis.set(quota_service.key_used(org_id), 600)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    assert await quota_service.available(org_id) == 0

    # Org purchases an add-on pack of 500 minutes (30,000 seconds)
    new_limit = await quota_service.increase_limit(org_id, delta_s=30000)
    assert new_limit == 30600

    # available() immediately reflects the new capacity
    assert await quota_service.available(org_id) == 30000


def test_compute_grace_s_helper():
    """Verify compute_grace_s calculates bounded grace correctly."""
    mock_plan = MagicMock()
    mock_plan.max_concurrent_calls = 5
    mock_plan.max_call_duration_sec = 360
    assert compute_grace_s(mock_plan) == 1800  # 5 * 360 = 1,800s (30 min)

    mock_plan.max_concurrent_calls = 10
    mock_plan.max_call_duration_sec = 600
    assert compute_grace_s(mock_plan) == 6000  # 10 * 600 = 6,000s (100 min)


@pytest.mark.asyncio
async def test_plan_limit_service_delegates_to_quota_meter(fake_redis):
    """Verify PlanLimitService.check_monthly_minutes delegates cleanly."""
    org_id = "org_plan_limit_test"
    quota_service = QuotaMeterService(fake_redis)

    # 1. Quota available
    await quota_service.set_limit(org_id, 600)
    await fake_redis.set(quota_service.key_used(org_id), 100)
    await fake_redis.set(quota_service.key_reserved(org_id), 0)

    mock_db = AsyncMock()
    plan_service = PlanLimitService(db=mock_db, redis=fake_redis)

    available = await plan_service.check_monthly_minutes(org_id)
    assert available == 500

    # 2. Quota exhausted: raises PlanLimitError (HTTP 402)
    await fake_redis.set(quota_service.key_used(org_id), 600)
    with pytest.raises(PlanLimitError) as exc_info:
        await plan_service.check_monthly_minutes(org_id)

    assert exc_info.value.status_code == 402
    assert "quota has been exhausted" in str(exc_info.value)
