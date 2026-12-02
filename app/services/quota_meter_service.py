"""
Quota meter service — live call minute metering using Redis atomic Lua scripts.

Handles reserve, extend, and settle lifecycle for live phone calls with
soft-limit and bounded-grace protection. PostgreSQL remains the source of truth;
Redis provides sub-millisecond concurrency and quota leasing.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
import logging
from typing import TYPE_CHECKING, Any

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

if TYPE_CHECKING:
    from app.models.plan import Plan

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Lua Scripts with plain-language comments on every single line
# ─────────────────────────────────────────────────────────────────────────────

RESERVE_LUA = """
-- KEYS[1]: org:{id}:quota:limit_s     (total plan + active grant seconds)
-- KEYS[2]: org:{id}:quota:used_s      (settled call seconds this cycle)
-- KEYS[3]: org:{id}:quota:reserved_s  (sum of live leased seconds)
-- KEYS[4]: org:{id}:lease:{call_id}   (seconds leased by this specific call)
-- ARGV[1]: lease_s                    (requested lease in seconds, e.g. 60)
-- ARGV[2]: grace_s                    (bounded grace allowance in seconds)
-- ARGV[3]: lease_ttl_s                (TTL for call lease key in seconds)

-- Step 1: Cold start check: verify if the quota limit key exists in Redis
if redis.call('EXISTS', KEYS[1]) == 0 then
    -- Return code -1 to tell the application to rebuild quota from PostgreSQL
    return {-1, 0, 0}
-- End of cold start check block
end

-- Step 2: Check for existing lease on this call_id to guarantee idempotency
local existing_lease = redis.call('GET', KEYS[4])
-- If an existing lease is found, do not double-reserve for the same call
if existing_lease then
    -- Refresh the lease key TTL to prevent premature expiration
    redis.call('EXPIRE', KEYS[4], ARGV[3])
    -- Read the configured limit for calculation
    local cur_limit = tonumber(redis.call('GET', KEYS[1]) or '0')
    -- Read the settled usage seconds
    local cur_used = tonumber(redis.call('GET', KEYS[2]) or '0')
    -- Read current active reservations
    local cur_res = tonumber(redis.call('GET', KEYS[3]) or '0')
    -- Calculate net remaining balance
    local remaining = cur_limit - cur_used - cur_res
    -- Return status 1 (GRANTED) with the existing lease duration
    return {1, remaining, tonumber(existing_lease)}
-- End of idempotency check block
end

-- Step 3: Parse numerical values from Redis and input arguments
local limit_s = tonumber(redis.call('GET', KEYS[1]) or '0')
-- Read settled usage seconds as a number
local used_s = tonumber(redis.call('GET', KEYS[2]) or '0')
-- Read active reservations as a number
local reserved_s = tonumber(redis.call('GET', KEYS[3]) or '0')
-- Parse requested lease seconds from the first argument
local lease_s = tonumber(ARGV[1])
-- Parse bounded grace seconds from the second argument
local grace_s = tonumber(ARGV[2])
-- Parse lease key TTL from the third argument
local ttl_s = tonumber(ARGV[3])

-- Step 4: Handle unlimited plans where limit_s is configured as -1
if limit_s == -1 then
    -- Atomically increment live reserved seconds pool
    redis.call('INCRBY', KEYS[3], lease_s)
    -- Store the call lease with expiration TTL
    redis.call('SET', KEYS[4], lease_s, 'EX', ttl_s)
    -- Return status 1 (GRANTED) with virtually unlimited remaining seconds
    return {1, 999999999, lease_s}
-- End of unlimited plan check block
end

-- Step 5: Calculate net remaining seconds before this reservation
local remaining = limit_s - used_s - reserved_s

-- Step 6: Case A - Normal quota available (remaining balance covers lease)
if remaining >= lease_s then
    -- Atomically increase reserved pool by requested lease seconds
    redis.call('INCRBY', KEYS[3], lease_s)
    -- Store call lease key with expiration TTL
    redis.call('SET', KEYS[4], lease_s, 'EX', ttl_s)
    -- Compute new remaining balance after lease is granted
    local new_rem = remaining - lease_s
    -- Return status 1 (GRANTED), remaining seconds, and lease seconds
    return {1, new_rem, lease_s}
-- Step 7: Case B - Bounded grace available (pool exhausted but grace covers lease)
elseif (remaining + grace_s) >= lease_s then
    -- Atomically increase reserved pool into bounded grace allowance
    redis.call('INCRBY', KEYS[3], lease_s)
    -- Store call lease key with expiration TTL
    redis.call('SET', KEYS[4], lease_s, 'EX', ttl_s)
    -- Compute new remaining balance which may be negative down to -grace_s
    local new_rem = remaining - lease_s
    -- Return status 2 (GRACE), remaining seconds, and lease seconds
    return {2, new_rem, lease_s}
-- Step 8: Case C - Quota and bounded grace fully exhausted
else
    -- Return status 0 (DENIED), current remaining seconds, and 0 leased
    return {0, remaining, 0}
-- End of quota allocation conditions
end
"""

EXTEND_LUA = """
-- KEYS[1]: org:{id}:quota:limit_s     (total plan + active grant seconds)
-- KEYS[2]: org:{id}:quota:used_s      (settled call seconds this cycle)
-- KEYS[3]: org:{id}:quota:reserved_s  (sum of live leased seconds)
-- KEYS[4]: org:{id}:lease:{call_id}   (seconds leased by this specific call)
-- ARGV[1]: lease_s                    (additional seconds to extend lease by)
-- ARGV[2]: grace_s                    (bounded grace allowance in seconds)
-- ARGV[3]: lease_ttl_s                (TTL for call lease key in seconds)

-- Step 1: Cold start check: verify if the quota limit key exists in Redis
if redis.call('EXISTS', KEYS[1]) == 0 then
    -- Return code -1 to tell the application to rebuild quota from PostgreSQL
    return {-1, 0, 0}
-- End of cold start check block
end

-- Step 2: Read current lease duration for this specific call
local existing = tonumber(redis.call('GET', KEYS[4]) or '0')
-- Read total quota limit from Redis
local limit_s = tonumber(redis.call('GET', KEYS[1]) or '0')
-- Read settled usage seconds from Redis
local used_s = tonumber(redis.call('GET', KEYS[2]) or '0')
-- Read active reservations from Redis
local reserved_s = tonumber(redis.call('GET', KEYS[3]) or '0')
-- Parse additional lease seconds requested from argument 1
local lease_s = tonumber(ARGV[1])
-- Parse bounded grace seconds from argument 2
local grace_s = tonumber(ARGV[2])
-- Parse lease key TTL from argument 3
local ttl_s = tonumber(ARGV[3])

-- Step 3: Handle unlimited plans where limit_s is configured as -1
if limit_s == -1 then
    -- Atomically increase reserved pool by extension duration
    redis.call('INCRBY', KEYS[3], lease_s)
    -- Calculate new total leased seconds for this call
    local new_lease = existing + lease_s
    -- Update call lease key and reset safety expiration TTL
    redis.call('SET', KEYS[4], new_lease, 'EX', ttl_s)
    -- Return status 1 (GRANTED) with unlimited remaining balance
    return {1, 999999999, new_lease}
-- End of unlimited plan check block
end

-- Step 4: Calculate net remaining seconds before extension
local remaining = limit_s - used_s - reserved_s

-- Step 5: Case A - Normal quota covers additional lease seconds
if remaining >= lease_s then
    -- Atomically increase reserved pool by additional lease seconds
    redis.call('INCRBY', KEYS[3], lease_s)
    -- Calculate new total leased seconds for this call
    local new_lease = existing + lease_s
    -- Update call lease key with new total and refresh expiration TTL
    redis.call('SET', KEYS[4], new_lease, 'EX', ttl_s)
    -- Compute new remaining balance after granting extension
    local new_rem = remaining - lease_s
    -- Return status 1 (GRANTED), remaining seconds, and new total lease
    return {1, new_rem, new_lease}
-- Step 6: Case B - Bounded grace covers additional lease seconds
elseif (remaining + grace_s) >= lease_s then
    -- Atomically increase reserved pool into bounded grace allowance
    redis.call('INCRBY', KEYS[3], lease_s)
    -- Calculate new total leased seconds for this call
    local new_lease = existing + lease_s
    -- Update call lease key with new total and refresh expiration TTL
    redis.call('SET', KEYS[4], new_lease, 'EX', ttl_s)
    -- Compute new remaining balance in grace
    local new_rem = remaining - lease_s
    -- Return status 2 (GRACE), remaining seconds, and new total lease
    return {2, new_rem, new_lease}
-- Step 7: Case C - Exhausted; deny extension but refresh TTL for wrap-up
else
    -- Check if this call still holds an active lease
    if existing > 0 then
        -- Refresh the lease key TTL so the call has time to politely say goodbye
        redis.call('EXPIRE', KEYS[4], ttl_s)
    -- End of existing lease check block
    end
    -- Return status 0 (DENIED), current remaining seconds, and current lease
    return {0, remaining, existing}
-- End of extend conditions
end
"""

SETTLE_LUA = """
-- KEYS[1]: org:{id}:quota:used_s      (settled call seconds this cycle)
-- KEYS[2]: org:{id}:quota:reserved_s  (sum of live leased seconds)
-- KEYS[3]: org:{id}:lease:{call_id}   (seconds leased by this specific call)
-- KEYS[4]: org:{id}:settled:{call_id} (idempotency key for settle)
-- ARGV[1]: actual_seconds             (final duration of the call in seconds)
-- ARGV[2]: settled_ttl_s              (retention TTL for settle marker)

-- Step 1: Idempotency check using atomic SET NX
local is_first_settle = redis.call('SET', KEYS[4], '1', 'EX', ARGV[2], 'NX')
-- If the settle marker already exists, this call was already settled
if not is_first_settle then
    -- Return 0 indicating duplicate settle was safely ignored
    return 0
-- End of idempotency check block
end

-- Step 2: Read seconds leased by this call
local leased = tonumber(redis.call('GET', KEYS[3]) or '0')
-- If the call held an active lease, release it from reserved pool
if leased > 0 then
    -- Decrement the org reserved seconds pool by the leased amount
    redis.call('DECRBY', KEYS[2], leased)
    -- Delete the call lease key
    redis.call('DEL', KEYS[3])
    -- Read current reserved pool value for safety validation
    local cur_reserved = tonumber(redis.call('GET', KEYS[2]) or '0')
    -- If reserved pool dropped below zero due to race conditions, clamp to zero
    if cur_reserved < 0 then
        -- Set reserved pool back to zero
        redis.call('SET', KEYS[2], '0')
    -- End of clamping check
    end
-- End of leased check block
end

-- Step 3: Add actual duration seconds to the org settled usage counter
local actual = tonumber(ARGV[1])
-- Check if actual call duration is positive
if actual > 0 then
    -- Atomically increment org used seconds by actual duration
    redis.call('INCRBY', KEYS[1], actual)
-- End of actual seconds check
end

-- Step 4: Return 1 indicating settle succeeded
return 1
"""


# ─────────────────────────────────────────────────────────────────────────────
# Enums and Data Models
# ─────────────────────────────────────────────────────────────────────────────

class LeaseStatus(StrEnum):
    GRANTED = "GRANTED"
    GRACE = "GRACE"
    DENIED = "DENIED"


@dataclass(frozen=True)
class LeaseResult:
    """Outcome of a reserve() or extend() call leasing attempt."""

    status: LeaseStatus
    remaining_s: int
    lease_s: int

    @property
    def is_granted(self) -> bool:
        return self.status == LeaseStatus.GRANTED

    @property
    def is_grace(self) -> bool:
        return self.status == LeaseStatus.GRACE

    @property
    def is_denied(self) -> bool:
        return self.status == LeaseStatus.DENIED

    @property
    def should_wrap_up(self) -> bool:
        """True if the call is in bounded grace and must initiate polite wrap-up."""
        return self.status == LeaseStatus.GRACE


def compute_grace_s(plan: Plan | Any) -> int:
    """
    Compute bounded grace allowance in seconds for a plan.

    Bounded grace = max_concurrent_calls * max_call_duration_sec
    Starter plan example: 5 concurrent * 360s = 1,800s (30 minutes).
    """
    max_concurrent = getattr(plan, "max_concurrent_calls", 5) or 5
    max_duration = getattr(plan, "max_call_duration_sec", 360) or 360
    return int(max_concurrent) * int(max_duration)


# ─────────────────────────────────────────────────────────────────────────────
# QuotaMeterService
# ─────────────────────────────────────────────────────────────────────────────

class QuotaMeterService:
    """
    Real-time minute quota enforcement and leasing service backed by Redis & Lua.

    Operates strictly in seconds. All hot-path call operations use Redis exclusively.
    """

    def __init__(self, redis_client: Redis) -> None:
        self._redis = redis_client
        # Pre-register atomic Lua scripts (registered once per service instance)
        self._reserve_script = self._redis.register_script(RESERVE_LUA)
        self._extend_script = self._redis.register_script(EXTEND_LUA)
        self._settle_script = self._redis.register_script(SETTLE_LUA)

    # ── Grace Calculation Helper ─────────────────────────────────────────────

    @staticmethod
    def compute_grace_s(plan: Plan | Any) -> int:
        """Calculate bounded grace allowance in seconds for a given plan."""
        return compute_grace_s(plan)

    # ── Key Naming Builders ──────────────────────────────────────────────────

    @staticmethod
    def key_limit(org_id: str) -> str:
        """Total plan seconds + active add-on grant seconds remaining."""
        return f"org:{org_id}:quota:limit_s"

    @staticmethod
    def key_used(org_id: str) -> str:
        """Settled call seconds for the current billing cycle."""
        return f"org:{org_id}:quota:used_s"

    @staticmethod
    def key_reserved(org_id: str) -> str:
        """Sum of live leased seconds currently held by active calls."""
        return f"org:{org_id}:quota:reserved_s"

    @staticmethod
    def key_lease(org_id: str, call_id: str) -> str:
        """Lease key for a specific live call (TTL-backed)."""
        return f"org:{org_id}:lease:{call_id}"

    @staticmethod
    def key_settled(org_id: str, call_id: str) -> str:
        """Idempotency marker for settled calls (NX with 7-day TTL)."""
        return f"org:{org_id}:settled:{call_id}"

    @staticmethod
    def key_active_leases(org_id: str) -> str:
        """Hash tracking active call leases for automatic TTL cleanup."""
        return f"org:{org_id}:active_leases"

    @staticmethod
    def key_rebuild_lock(org_id: str) -> str:
        """Distributed lock key to prevent concurrent DB rebuild races."""
        return f"org:{org_id}:quota:rebuild_lock"

    # ── Core Metering Operations ─────────────────────────────────────────────

    async def reserve(
        self,
        org_id: str,
        call_id: str,
        lease_s: int = 60,
        grace_s: int = 0,
        lease_ttl_s: int = 120,
        db: AsyncSession | None = None,
    ) -> LeaseResult:
        """
        Attempt to reserve lease_s seconds for a starting call.

        Returns LeaseResult:
          - GRANTED: Remaining quota is sufficient.
          - GRACE: Quota pool is exhausted, but bounded grace allowance permits this call.
                   The caller must initiate wrap-up.
          - DENIED: Even bounded grace is fully spent. Call cannot proceed.
        """
        keys = [
            self.key_limit(org_id),
            self.key_used(org_id),
            self.key_reserved(org_id),
            self.key_lease(org_id, call_id),
        ]
        args = [lease_s, grace_s, lease_ttl_s]

        raw = await self._reserve_script(keys=keys, args=args)
        status_code, remaining, leased = int(raw[0]), int(raw[1]), int(raw[2])

        # Handle cold start: keys not yet initialized in Redis
        if status_code == -1:
            if db is not None:
                logger.info("Cold start detected for org %s; rebuilding quota from PostgreSQL", org_id)
                await self.rebuild_from_db(org_id, db)
                raw = await self._reserve_script(keys=keys, args=args)
                status_code, remaining, leased = int(raw[0]), int(raw[1]), int(raw[2])
            else:
                logger.warning("Cold start for org %s but no DB session provided to rebuild", org_id)
                return LeaseResult(status=LeaseStatus.DENIED, remaining_s=0, lease_s=0)

        status = self._map_status(status_code)
        if status != LeaseStatus.DENIED:
            await self._redis.hset(self.key_active_leases(org_id), call_id, leased)

        return LeaseResult(status=status, remaining_s=remaining, lease_s=leased)

    async def extend(
        self,
        org_id: str,
        call_id: str,
        lease_s: int = 60,
        grace_s: int = 0,
        lease_ttl_s: int = 120,
        db: AsyncSession | None = None,
    ) -> LeaseResult:
        """
        Extend an existing live call lease by lease_s seconds and refresh TTL.

        If remaining seconds are exhausted, enters GRACE (soft limit) or returns DENIED.
        """
        keys = [
            self.key_limit(org_id),
            self.key_used(org_id),
            self.key_reserved(org_id),
            self.key_lease(org_id, call_id),
        ]
        args = [lease_s, grace_s, lease_ttl_s]

        raw = await self._extend_script(keys=keys, args=args)
        status_code, remaining, leased = int(raw[0]), int(raw[1]), int(raw[2])

        if status_code == -1:
            if db is not None:
                await self.rebuild_from_db(org_id, db)
                raw = await self._extend_script(keys=keys, args=args)
                status_code, remaining, leased = int(raw[0]), int(raw[1]), int(raw[2])
            else:
                return LeaseResult(status=LeaseStatus.DENIED, remaining_s=0, lease_s=0)

        status = self._map_status(status_code)
        if status != LeaseStatus.DENIED:
            await self._redis.hset(self.key_active_leases(org_id), call_id, leased)

        return LeaseResult(status=status, remaining_s=remaining, lease_s=leased)

    async def settle(
        self,
        org_id: str,
        call_id: str,
        actual_seconds: int,
        settled_ttl_s: int = 604800,  # 7 days
    ) -> bool:
        """
        Settle a finished call: releases reserved lease, records actual seconds used.

        Fully idempotent: calling settle() multiple times for the same call_id has no effect.
        Returns True on first settlement, False on duplicate attempts.
        """
        keys = [
            self.key_used(org_id),
            self.key_reserved(org_id),
            self.key_lease(org_id, call_id),
            self.key_settled(org_id, call_id),
        ]
        args = [actual_seconds, settled_ttl_s]

        res = await self._settle_script(keys=keys, args=args)
        await self._redis.hdel(self.key_active_leases(org_id), call_id)
        return bool(res == 1)

    async def available(self, org_id: str, db: AsyncSession | None = None) -> int:
        """
        Return the net available calling seconds (limit - used - reserved).

        Returns 999999999 for unlimited plans (-1).
        Reconciles any TTL-expired leases before calculating.
        """
        # Reclaim any leases that expired in Redis due to worker crashes
        await self.reconcile_expired_leases(org_id)

        limit_raw = await self._redis.get(self.key_limit(org_id))
        if limit_raw is None:
            if db is not None:
                await self.rebuild_from_db(org_id, db)
                limit_raw = await self._redis.get(self.key_limit(org_id))
            else:
                return 0

        limit_s = int(limit_raw or 0)
        if limit_s == -1:
            return 999999999

        used_raw = await self._redis.get(self.key_used(org_id))
        reserved_raw = await self._redis.get(self.key_reserved(org_id))

        used_s = int(used_raw or 0)
        reserved_s = int(reserved_raw or 0)

        return limit_s - used_s - reserved_s

    # ── Limit Administration ─────────────────────────────────────────────────

    async def set_limit(self, org_id: str, limit_s: int) -> None:
        """Directly set the total available limit in seconds."""
        await self._redis.set(self.key_limit(org_id), limit_s)

    async def increase_limit(self, org_id: str, delta_s: int) -> int:
        """
        Atomically increment the total limit by delta_s seconds (e.g. add-on pack purchase).

        Returns the new total limit in seconds.
        """
        return await self._redis.incrby(self.key_limit(org_id), delta_s)

    async def decrease_limit(self, org_id: str, delta_s: int) -> int:
        """
        Atomically decrement the total limit by delta_s seconds (e.g. expired add-on grant).
        Clamps to zero if total limit drops below zero.
        """
        new_limit = await self._redis.decrby(self.key_limit(org_id), delta_s)
        if new_limit < 0:
            await self._redis.set(self.key_limit(org_id), 0)
            return 0
        return new_limit

    # ── Lease Expiry Reconciler ──────────────────────────────────────────────

    async def reconcile_expired_leases(self, org_id: str) -> int:
        """
        Scans active lease records. If a call's lease key expired in Redis via TTL,
        reclaims its reserved seconds so quota is never permanently leaked.

        Returns total seconds reclaimed.
        """
        active_key = self.key_active_leases(org_id)
        active_leases = await self._redis.hgetall(active_key)
        if not active_leases:
            return 0

        reclaimed_s = 0
        for call_id, lease_s_str in active_leases.items():
            lease_key = self.key_lease(org_id, call_id)
            if not await self._redis.exists(lease_key):
                lease_s = int(lease_s_str)
                reclaimed_s += lease_s
                await self._redis.hdel(active_key, call_id)
                new_res = await self._redis.decrby(self.key_reserved(org_id), lease_s)
                if new_res < 0:
                    await self._redis.set(self.key_reserved(org_id), 0)

        if reclaimed_s > 0:
            logger.info("Reclaimed %d expired lease seconds for org %s", reclaimed_s, org_id)
        return reclaimed_s

    # ── PostgreSQL Rebuild (Cold Start / Cache Invalidation) ─────────────────

    async def rebuild_from_db(self, org_id: str, session: AsyncSession) -> tuple[int, int]:
        """
        Recompute limit_s and used_s from PostgreSQL with distributed locking.

        - limit = monthly plan seconds + active, non-expired MinuteGrant rows remaining
        - used  = settled call duration seconds in the current calendar month

        Returns (limit_s, used_s).
        """
        lock_key = self.key_rebuild_lock(org_id)
        acquired = await self._redis.set(lock_key, "1", ex=10, nx=True)

        if not acquired:
            # Another process is rebuilding; wait briefly and read the result
            for _ in range(20):
                await asyncio.sleep(0.1)
                limit_val = await self._redis.get(self.key_limit(org_id))
                used_val = await self._redis.get(self.key_used(org_id))
                if limit_val is not None and used_val is not None:
                    return int(limit_val), int(used_val)

        try:
            from app.core.time import utcnow
            from app.models.call import Call
            from app.models.enums import CallStatus, MinuteGrantStatus
            from app.models.minute_grant import MinuteGrant
            from app.models.subscription import Subscription

            now = utcnow()
            start_of_month = datetime(now.year, now.month, 1)

            # 1. Load subscription and plan
            sub_res = await session.execute(
                select(Subscription)
                .options(joinedload(Subscription.plan))
                .where(Subscription.organization_id == org_id)
            )
            subscription = sub_res.scalar_one_or_none()

            if subscription and subscription.plan:
                plan = subscription.plan
                plan_minutes = plan.max_minutes_per_month
                plan_limit_s = -1 if plan_minutes == -1 else plan_minutes * 60
            else:
                # Default Starter plan: 1,500 min = 90,000s
                plan_limit_s = 90000

            # 2. Add remaining seconds from ACTIVE, non-expired minute grants
            grants_res = await session.execute(
                select(MinuteGrant).where(
                    MinuteGrant.organization_id == org_id,
                    MinuteGrant.status == MinuteGrantStatus.ACTIVE,
                )
            )
            grants = grants_res.scalars().all()
            active_grant_seconds = 0
            for g in grants:
                if g.expires_at is None or g.expires_at > now:
                    remaining_g = max(0, g.seconds_granted - g.seconds_used)
                    active_grant_seconds += remaining_g

            if plan_limit_s == -1:
                total_limit_s = -1
            else:
                total_limit_s = plan_limit_s + active_grant_seconds

            # 3. Compute used seconds from Call records for current billing cycle
            calls_res = await session.execute(
                select(func.coalesce(func.sum(Call.duration_sec), 0)).where(
                    Call.organization_id == org_id,
                    Call.created_at >= start_of_month,
                    Call.status != CallStatus.QUEUED,
                )
            )
            used_s = int(calls_res.scalar_one() or 0)

            # 4. Atomically persist to Redis
            await self._redis.set(self.key_limit(org_id), total_limit_s)
            await self._redis.set(self.key_used(org_id), used_s)
            if not await self._redis.exists(self.key_reserved(org_id)):
                await self._redis.set(self.key_reserved(org_id), 0)

            return total_limit_s, used_s

        finally:
            await self._redis.delete(lock_key)

    async def reserve_for_new_call(
        self,
        org_id: str,
        call_id: str,
        plan: Plan | Any | None = None,
        db: AsyncSession | None = None,
    ) -> tuple[bool, LeaseResult]:
        """
        Attempt to reserve an initial 60-second lease for a newly starting call.

        Rules:
        - Reconciles any expired leases for the org first so crashed calls free reserved seconds.
        - Computes bounded grace allowance = concurrent_calls * max_call_duration_sec.
        - Only GRANTED allows a new call to proceed.
        - GRACE for a NEW call is treated like DENIED (new calls are blocked when the pool is exhausted).
          Any lease granted under GRACE is immediately released with 0 seconds so no lease is left behind.
        - Returns (allowed: bool, lease_result: LeaseResult).
        """
        # 1. Reconcile any crashed/expired leases before reserving
        await self.reconcile_expired_leases(org_id)

        # 2. Compute grace allowance
        grace_s = compute_grace_s(plan) if plan else 1800

        # 3. Request initial 60s lease
        res = await self.reserve(org_id, call_id, lease_s=60, grace_s=grace_s, db=db)

        # 4. Strict check for new calls: only GRANTED proceeds
        if res.status != LeaseStatus.GRANTED:
            if res.status == LeaseStatus.GRACE:
                # Release the lease immediately so no lease or reserved seconds linger
                await self.settle(org_id, call_id, actual_seconds=0)
            return False, res

        return True, res

    @staticmethod
    def _map_status(code: int) -> LeaseStatus:
        if code == 1:
            return LeaseStatus.GRANTED
        if code == 2:
            return LeaseStatus.GRACE
        return LeaseStatus.DENIED


# ─────────────────────────────────────────────────────────────────────────────
# Post-Call Hook & Unified Call Usage Finalization
# ─────────────────────────────────────────────────────────────────────────────

def post_call_metering_hook(
    call_id: str,
    org_id: str,
    duration_sec: int,
    source: str,
) -> None:
    """
    Hook for post-call Celery tasks (Step 4).
    Enqueues settle_call_usage(call_id) to persist usage records and minute ledgers to PostgreSQL.
    """
    logger.debug(
        "post_call_metering_hook dispatching settle_call_usage: call_id=%s, org_id=%s, duration=%ds, source=%s",
        call_id, org_id, duration_sec, source,
    )
    try:
        from app.tasks.billing_tasks import settle_call_usage
        settle_call_usage.delay(call_id)
    except Exception as exc:
        logger.warning("Failed to enqueue settle_call_usage for call %s: %s", call_id, exc)


async def finalize_call_usage(
    call_id: str,
    org_id: str,
    seconds: int,
    source: str,
    redis_client: Redis | None = None,
    db: AsyncSession | None = None,
) -> bool:
    """
    Unified call finalization function.

    Called from every call end path:
      - WebSocket disconnect
      - Normal hangup
      - Error / exception handler
      - Exotel / Twilio provider terminal status callback

    Guarantees:
      - Strictly idempotent: settle() uses SET NX with 7-day TTL.
      - Authoritative provider duration preference: If provider callback reports
        authoritative duration, it updates Redis used_s by the difference and
        logs if the difference exceeds 3 seconds.
      - Calls post_call_metering_hook for background Celery persistence.
    """
    from app.redis_client import get_redis

    r = redis_client or get_redis()
    quota_service = QuotaMeterService(r)

    duration_key = f"org:{org_id}:settled_duration:{call_id}"
    source_key = f"org:{org_id}:settled_source:{call_id}"

    # 1. Attempt initial settle
    settled = await quota_service.settle(org_id, call_id, actual_seconds=seconds)

    if settled:
        # First time this call is settled
        await r.set(duration_key, seconds, ex=604800)
        await r.set(source_key, source, ex=604800)
        post_call_metering_hook(call_id, org_id, seconds, source)
        return True

    # 2. Already settled: check if this is an authoritative provider callback updating duration
    is_provider = source.lower() in (
        "exotel", "twilio", "provider", "exotel_terminal", "twilio_status", "provider_callback"
    )
    if is_provider:
        prev_duration_raw = await r.get(duration_key)
        prev_source = await r.get(source_key) or ""

        if prev_duration_raw is not None and prev_source != source:
            prev_duration = int(prev_duration_raw)
            diff = abs(seconds - prev_duration)
            if diff > 3:
                logger.info(
                    "Provider (%s) authoritative duration %ds differs from local (%s) %ds by %ds for call %s",
                    source, seconds, prev_source, prev_duration, diff, call_id,
                )
            delta = seconds - prev_duration
            if delta != 0:
                await r.incrby(quota_service.key_used(org_id), delta)
                await r.set(duration_key, seconds, ex=604800)
                await r.set(source_key, source, ex=604800)

            if db is not None:
                from app.models.call import Call
                exec_res = await db.execute(select(Call).where(Call.id == call_id))
                call_row = exec_res.scalar_one_or_none()
                if hasattr(call_row, "__await__"):
                    call_row = await call_row
                if call_row is not None:
                    call_row.duration_sec = seconds
                    await db.commit()

            return True

    return False

