"""
Tests for Step 4: Post-Call Persistence, Ledger Audit, and Quota Reconciliation.

What this file does / Why it lives here:
This module verifies that Celery post-call tasks reliably record minute consumption
into PostgreSQL (MinuteLedger and MinuteGrant tables), enforce soonest-expiry ordering,
prevent double-spending via row-level locks, maintain strict transaction atomicity,
expire stale add-on grants, and reconcile Redis quota caches from PostgreSQL.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import random
from typing import AsyncIterator
from unittest.mock import patch

import fakeredis.aioredis
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.core.ids import new_id
from app.core.time import utcnow
from app.models.agent import Agent
from app.models.call import Call
from app.models.enums import (
    CallDirection,
    CallStatus,
    MinuteGrantSource,
    MinuteGrantStatus,
    MinuteLedgerEntryType,
    PhoneNumberDirection,
    TelephonyProviderName,
)
from app.models.minute_grant import MinuteGrant
from app.models.minute_ledger import MinuteLedger
from app.models.organization import Organization
from app.models.phone_number import PhoneNumber
from app.models.plan import Plan
from app.models.subscription import Subscription
from app.models.subscription_feature import SubscriptionFeature
from app.models.usage_record import UsageRecord
from app.services.quota_meter_service import QuotaMeterService
from app.tasks.billing_tasks import (
    _expire_minute_grants_async,
    _reconcile_quota_async,
    _settle_call_usage_async,
    _sync_billing_cycle_limits_async,
)


# ── Test Database & Redis Fixtures ───────────────────────────────────────────

@pytest.fixture
def fake_redis() -> fakeredis.aioredis.FakeRedis:
    """Isolated async FakeRedis client for quota testing."""
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


@pytest.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """Provides a fresh AsyncSession against the test database (vocai_test)."""
    engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


def _random_phone() -> str:
    return f"+91{random.randint(7000000000, 9999999999)}"


async def _create_test_hierarchy(
    db: AsyncSession,
    *,
    plan_minutes: int = 1500,
    org_name: str = "Test Org",
) -> tuple[Organization, Agent, PhoneNumber, Subscription, Plan]:
    """Helper to provision a complete tenant hierarchy for call tests."""
    org_id = new_id()
    org = Organization(id=org_id, name=org_name, slug=f"org-{org_id}")
    db.add(org)

    from decimal import Decimal
    plan_id = new_id()
    plan = Plan(
        id=plan_id,
        name=f"Plan-{plan_id}",
        price_monthly=Decimal("1999.00"),
        price_yearly=Decimal("19990.00"),
        max_agents=2,
        max_calls_per_month=1000,
        max_minutes_per_month=plan_minutes,
        max_contacts=1000,
        max_concurrent_calls=5,
        max_call_duration_sec=360,
    )
    db.add(plan)

    now = utcnow()
    sub_id = new_id()
    sub = Subscription(
        id=sub_id,
        organization_id=org_id,
        plan_id=plan_id,
        current_period_start=datetime(now.year, now.month, 1),
        current_period_end=datetime(now.year, now.month, 1) + timedelta(days=30),
    )
    db.add(sub)

    feat = SubscriptionFeature(
        id=new_id(),
        subscription_id=sub_id,
        feature_key="minutes",
        feature_name="Calling Minutes",
        limit_value=plan_minutes,
        used_value=0,
        is_enabled=True,
    )
    db.add(feat)

    agent_id = new_id()
    agent = Agent(id=agent_id, organization_id=org_id, name="Support Agent")
    db.add(agent)

    phone_id = new_id()
    phone = PhoneNumber(
        id=phone_id,
        organization_id=org_id,
        number=_random_phone(),
        provider=TelephonyProviderName.EXOTEL,
        direction=PhoneNumberDirection.BOTH,
    )
    db.add(phone)

    await db.commit()
    return org, agent, phone, sub, plan


async def _create_test_call(
    db: AsyncSession,
    *,
    org: Organization,
    agent: Agent,
    phone: PhoneNumber,
    duration_sec: int,
) -> Call:
    """Helper to provision a completed call in PostgreSQL."""
    call = Call(
        id=new_id(),
        organization_id=org.id,
        agent_id=agent.id,
        phone_number_id=phone.id,
        direction=CallDirection.OUTBOUND,
        from_number=phone.number,
        to_number=_random_phone(),
        status=CallStatus.COMPLETED,
        duration_sec=duration_sec,
        started_at=utcnow() - timedelta(seconds=duration_sec),
        ended_at=utcnow(),
    )
    db.add(call)
    await db.commit()
    return call


# ── Step 4 Verification Tests ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_same_call_settled_twice_idempotent(db_session: AsyncSession, fake_redis: fakeredis.aioredis.FakeRedis):
    """
    Test 1: Same call settled twice -> ledger and grants unchanged the second time.
    Verifies that duplicate execution changes nothing and avoids double-counting.
    """
    org, agent, phone, sub, plan = await _create_test_hierarchy(db_session, plan_minutes=1500)
    call = await _create_test_call(db_session, org=org, agent=agent, phone=phone, duration_sec=120)

    # 1. First settlement
    res1 = await _settle_call_usage_async(db=db_session, call_id=call.id, redis=fake_redis)
    assert res1["settled"] is True
    assert res1["billable_seconds"] == 120
    assert res1["plan_covered_seconds"] == 120

    # Verify 1 ledger row created
    ledgers_stmt = select(MinuteLedger).where(MinuteLedger.call_id == call.id)
    ledgers1 = list((await db_session.execute(ledgers_stmt)).scalars().all())
    assert len(ledgers1) == 1
    assert ledgers1[0].entry_type == MinuteLedgerEntryType.PLAN_USAGE
    assert ledgers1[0].seconds_delta == -120

    # 2. Second settlement (simulating duplicate webhook / celery retry)
    res2 = await _settle_call_usage_async(db=db_session, call_id=call.id, redis=fake_redis)
    assert res2["settled"] is False
    assert res2["reason"] == "already_settled"

    # Verify ledger entries remain unchanged
    ledgers2 = list((await db_session.execute(ledgers_stmt)).scalars().all())
    assert len(ledgers2) == 1
    assert ledgers2[0].id == ledgers1[0].id


@pytest.mark.asyncio
async def test_call_spans_plan_and_two_grants_in_expires_at_order(
    db_session: AsyncSession,
    fake_redis: fakeredis.aioredis.FakeRedis,
):
    """
    Test 2: Call that uses plan seconds then 2 grants in expires_at order -> correct ledger rows and balances.
    Confirms consumption order uses expires_at ASC (soonest expiry first), NOT FIFO by created_at.
    """
    # Org has 60 seconds (1 minute) in monthly plan
    org, agent, phone, sub, plan = await _create_test_hierarchy(db_session, plan_minutes=1)

    now = utcnow()
    # Grant A: created 5 days ago, expires in 10 days, 100 seconds
    grant_a = MinuteGrant(
        id=new_id(),
        organization_id=org.id,
        source=MinuteGrantSource.ADMIN_GRANT,
        seconds_granted=100,
        seconds_used=0,
        expires_at=now + timedelta(days=10),
        status=MinuteGrantStatus.ACTIVE,
        created_at=now - timedelta(days=5),
    )
    # Grant B: created 1 day ago (LATER), expires in 2 days (SOONER), 100 seconds
    grant_b = MinuteGrant(
        id=new_id(),
        organization_id=org.id,
        source=MinuteGrantSource.ADDON_PURCHASE,
        seconds_granted=100,
        seconds_used=0,
        expires_at=now + timedelta(days=2),
        status=MinuteGrantStatus.ACTIVE,
        created_at=now - timedelta(days=1),
    )
    db_session.add_all([grant_a, grant_b])
    await db_session.commit()

    # Call duration: 180 seconds
    # Breakdown:
    #   1. 60s from Plan (plan balance drops from 60 to 0)
    #   2. 100s from Grant B (expires in 2 days, soonest expiry!) -> Grant B becomes EXHAUSTED
    #   3. 20s from Grant A (expires in 10 days) -> Grant A seconds_used becomes 20 (80s remaining)
    call = await _create_test_call(db_session, org=org, agent=agent, phone=phone, duration_sec=180)

    res = await _settle_call_usage_async(db=db_session, call_id=call.id, redis=fake_redis)
    assert res["settled"] is True
    assert res["billable_seconds"] == 180
    assert res["plan_covered_seconds"] == 60
    assert res["addon_seconds"] == 120
    assert res["balance_after_seconds"] == 80  # 80s remaining in Grant A

    # Verify Grant status and usage
    await db_session.refresh(grant_b)
    await db_session.refresh(grant_a)
    assert grant_b.seconds_used == 100
    assert grant_b.status == MinuteGrantStatus.EXHAUSTED  # Soonest expiry consumed first!
    assert grant_a.seconds_used == 20
    assert grant_a.status == MinuteGrantStatus.ACTIVE

    # Verify MinuteLedger rows and balance snapshots
    ledgers_stmt = select(MinuteLedger).where(MinuteLedger.call_id == call.id)
    ledgers = list((await db_session.execute(ledgers_stmt)).scalars().all())
    assert len(ledgers) == 3

    # Plan usage (-60s). Balance before was 60 + 100 + 100 = 260s. After: 200s
    plan_ledgers = [l for l in ledgers if l.entry_type == MinuteLedgerEntryType.PLAN_USAGE]
    assert len(plan_ledgers) == 1
    assert plan_ledgers[0].seconds_delta == -60
    assert plan_ledgers[0].balance_after_seconds == 200

    # Add-on usage from Grant B (-100s). Balance after: 100s
    grant_b_ledgers = [l for l in ledgers if l.minute_grant_id == grant_b.id]
    assert len(grant_b_ledgers) == 1
    assert grant_b_ledgers[0].seconds_delta == -100
    assert grant_b_ledgers[0].balance_after_seconds == 100

    # Add-on usage from Grant A (-20s). Balance after: 80s
    grant_a_ledgers = [l for l in ledgers if l.minute_grant_id == grant_a.id]
    assert len(grant_a_ledgers) == 1
    assert grant_a_ledgers[0].seconds_delta == -20
    assert grant_a_ledgers[0].balance_after_seconds == 80


@pytest.mark.asyncio
async def test_two_concurrent_calls_racing_nearly_empty_grant_no_double_spend(
    fake_redis: fakeredis.aioredis.FakeRedis,
):
    """
    Test 3: Two calls finishing at the same instant with one nearly empty grant -> no seconds spent twice.
    Verifies PostgreSQL row-level locking (SELECT ... FOR UPDATE) prevents race conditions.
    """
    engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)

    async with session_factory() as db_setup:
        # Org with 0 plan minutes remaining
        org, agent, phone, sub, plan = await _create_test_hierarchy(db_setup, plan_minutes=0)
        # 1 active grant with only 30 seconds remaining (60 granted, 30 used)
        grant = MinuteGrant(
            id=new_id(),
            organization_id=org.id,
            source=MinuteGrantSource.ADDON_PURCHASE,
            seconds_granted=60,
            seconds_used=30,
            expires_at=utcnow() + timedelta(days=5),
            status=MinuteGrantStatus.ACTIVE,
        )
        db_setup.add(grant)
        await db_setup.commit()

        call1 = await _create_test_call(db_setup, org=org, agent=agent, phone=phone, duration_sec=30)
        call2 = await _create_test_call(db_setup, org=org, agent=agent, phone=phone, duration_sec=30)
        grant_id = grant.id
        org_id = org.id

    # Run settlements concurrently on two independent database sessions
    async def _settle_worker(cid: str) -> dict:
        async with session_factory() as db:
            return await _settle_call_usage_async(db=db, call_id=cid, redis=fake_redis)

    results = await asyncio.gather(_settle_worker(call1.id), _settle_worker(call2.id))
    assert all(r["settled"] for r in results)

    # Verify that exactly 30 seconds were deducted across both calls and no seconds spent twice
    async with session_factory() as db_check:
        grant_final = (await db_check.execute(select(MinuteGrant).where(MinuteGrant.id == grant_id))).scalar_one()
        assert grant_final.seconds_used == 60  # Fully consumed, not 90!
        assert grant_final.status == MinuteGrantStatus.EXHAUSTED

        # Total seconds deducted from this grant across all ledger rows must equal exactly 30
        grant_ledger_sum = (
            await db_check.execute(
                select(func.coalesce(func.sum(func.abs(MinuteLedger.seconds_delta)), 0)).where(
                    MinuteLedger.minute_grant_id == grant_id,
                    MinuteLedger.entry_type == MinuteLedgerEntryType.ADDON_USAGE,
                )
            )
        ).scalar_one()
        assert grant_ledger_sum == 30

    await engine.dispose()


@pytest.mark.asyncio
async def test_transaction_rollback_on_failure_resets_state(
    db_session: AsyncSession,
    fake_redis: fakeredis.aioredis.FakeRedis,
):
    """
    Test 4: Failure after the ledger write but before the grant update -> whole transaction rolled back.
    Ensures complete atomicity and prevents ledger/grant desynchronization on errors.
    """
    org, agent, phone, sub, plan = await _create_test_hierarchy(db_session, plan_minutes=0)

    grant = MinuteGrant(
        id=new_id(),
        organization_id=org.id,
        source=MinuteGrantSource.ADDON_PURCHASE,
        seconds_granted=100,
        seconds_used=0,
        expires_at=utcnow() + timedelta(days=5),
        status=MinuteGrantStatus.ACTIVE,
    )
    db_session.add(grant)
    await db_session.commit()

    call = await _create_test_call(db_session, org=org, agent=agent, phone=phone, duration_sec=50)
    call_id = call.id
    grant_id = grant.id

    # Simulate an error right before commit
    with patch.object(db_session, "commit", side_effect=RuntimeError("Simulated DB commit crash")):
        with pytest.raises(RuntimeError, match="Simulated DB commit crash"):
            await _settle_call_usage_async(db=db_session, call_id=call_id, redis=fake_redis)

    # Roll back session
    await db_session.rollback()

    # Verify nothing was saved in PostgreSQL
    ledgers = list(
        (
            await db_session.execute(
                select(MinuteLedger).where(MinuteLedger.call_id == call_id)
            )
        ).scalars().all()
    )
    assert len(ledgers) == 0

    reloaded_grant = (await db_session.execute(select(MinuteGrant).where(MinuteGrant.id == grant_id))).scalar_one()
    assert reloaded_grant.seconds_used == 0
    assert reloaded_grant.status == MinuteGrantStatus.ACTIVE

    # Now run cleanly (simulating Celery retry)
    res = await _settle_call_usage_async(db=db_session, call_id=call_id, redis=fake_redis)
    assert res["settled"] is True
    reloaded_grant_after = (await db_session.execute(select(MinuteGrant).where(MinuteGrant.id == grant_id))).scalar_one()
    assert reloaded_grant_after.seconds_used == 50


@pytest.mark.asyncio
async def test_expire_minute_grants_task(
    db_session: AsyncSession,
    fake_redis: fakeredis.aioredis.FakeRedis,
):
    """
    Test 5: Expired grant -> EXPIRED, EXPIRY ledger row, Redis limit lowered.
    Confirms periodic expiration sweeps deduct unused seconds and sync Redis limit.
    """
    org, agent, phone, sub, plan = await _create_test_hierarchy(db_session, plan_minutes=1500)
    quota_service = QuotaMeterService(fake_redis)

    # Set initial Redis limit to 1,000s
    await fake_redis.set(quota_service.key_limit(org.id), 1000)
    await fake_redis.set(quota_service.key_used(org.id), 0)
    await fake_redis.set(quota_service.key_reserved(org.id), 0)

    # Create an expired grant with 100 unspent seconds
    now = utcnow()
    expired_grant = MinuteGrant(
        id=new_id(),
        organization_id=org.id,
        source=MinuteGrantSource.ADDON_PURCHASE,
        seconds_granted=150,
        seconds_used=50,  # 100 unspent seconds
        expires_at=now - timedelta(hours=2),  # Expired in past
        status=MinuteGrantStatus.ACTIVE,
    )
    db_session.add(expired_grant)
    await db_session.commit()

    # Execute expire task
    res = await _expire_minute_grants_async(db=db_session, redis=fake_redis)
    assert res["expired_grants"] >= 1
    assert res["seconds_deducted"] >= 100

    # Verify Grant status in DB
    await db_session.refresh(expired_grant)
    assert expired_grant.status == MinuteGrantStatus.EXPIRED

    # Verify EXPIRY ledger row in DB
    expiry_ledger = (
        await db_session.execute(
            select(MinuteLedger).where(
                MinuteLedger.minute_grant_id == expired_grant.id,
                MinuteLedger.entry_type == MinuteLedgerEntryType.EXPIRY,
            )
        )
    ).scalar_one_or_none()
    assert expiry_ledger is not None
    assert expiry_ledger.seconds_delta == -100

    # Verify Redis limit was lowered by 100s: 1000 - 100 = 900
    r_limit = int(await fake_redis.get(quota_service.key_limit(org.id)))
    assert r_limit == 900


@pytest.mark.asyncio
async def test_reconcile_quota_repairs_wiped_redis_from_postgres(
    db_session: AsyncSession,
    fake_redis: fakeredis.aioredis.FakeRedis,
):
    """
    Test 6: Redis wiped -> reconcile repairs it from PostgreSQL.
    Verifies that the 5-minute quota reconciler correctly detects missing Redis state
    and reconstructs used_s and limit_s from PostgreSQL calls and active grants.
    """
    # Org with 1,500 min plan (90,000s)
    org, agent, phone, sub, plan = await _create_test_hierarchy(db_session, plan_minutes=1500)
    quota_service = QuotaMeterService(fake_redis)

    # Active grant with 300s
    grant = MinuteGrant(
        id=new_id(),
        organization_id=org.id,
        source=MinuteGrantSource.ADMIN_GRANT,
        seconds_granted=300,
        seconds_used=0,
        expires_at=utcnow() + timedelta(days=10),
        status=MinuteGrantStatus.ACTIVE,
    )
    db_session.add(grant)

    # Call with 150s duration
    call = await _create_test_call(db_session, org=org, agent=agent, phone=phone, duration_sec=150)
    await db_session.commit()

    # Wipe Redis completely
    await fake_redis.flushdb()
    assert await fake_redis.get(quota_service.key_limit(org.id)) is None
    assert await fake_redis.get(quota_service.key_used(org.id)) is None

    # Run reconciler
    res = await _reconcile_quota_async(db=db_session, redis=fake_redis)
    assert org.id in res["repaired"]

    # Verify Redis state repaired from PostgreSQL:
    # limit_s = 90,000 (plan) + 300 (grant) = 90,300
    # used_s = 150 (call duration)
    # reserved_s = 0
    assert int(await fake_redis.get(quota_service.key_limit(org.id))) == 90300
    assert int(await fake_redis.get(quota_service.key_used(org.id))) == 150
    assert int(await fake_redis.get(quota_service.key_reserved(org.id))) == 0


@pytest.mark.asyncio
async def test_sync_billing_cycle_limits(
    db_session: AsyncSession,
    fake_redis: fakeredis.aioredis.FakeRedis,
):
    """
    Test 7: Start of new billing cycle -> resets used_s=0 and recomputes limit_s.
    """
    org, agent, phone, sub, plan = await _create_test_hierarchy(db_session, plan_minutes=1500)
    quota_service = QuotaMeterService(fake_redis)

    # Dirty Redis state from old cycle
    await fake_redis.set(quota_service.key_used(org.id), 85000)
    await fake_redis.set(quota_service.key_limit(org.id), 90000)

    # Add active grant
    grant = MinuteGrant(
        id=new_id(),
        organization_id=org.id,
        source=MinuteGrantSource.ADDON_PURCHASE,
        seconds_granted=600,
        seconds_used=100,  # 500 remaining
        expires_at=utcnow() + timedelta(days=15),
        status=MinuteGrantStatus.ACTIVE,
    )
    db_session.add(grant)
    await db_session.commit()

    # Run cycle sync for this org
    res = await _sync_billing_cycle_limits_async(db=db_session, redis=fake_redis, org_id=org.id)
    assert org.id in res["synced_orgs"]

    # Verify used_s reset to 0 and limit recomputed: 90000 + 500 = 90500
    assert int(await fake_redis.get(quota_service.key_used(org.id))) == 0
    assert int(await fake_redis.get(quota_service.key_limit(org.id))) == 90500
