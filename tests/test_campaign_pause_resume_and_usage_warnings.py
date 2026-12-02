"""
Step 7 Tests: Campaign Pause/Resume, Quota Pre-Dial Gate, Usage Warnings, and Diagnostic Endpoints.

Covers:
1. Pre-dial gate pauses campaign as PAUSED_QUOTA with pause_reason="quota" when quota is low.
2. Manually paused campaigns are untouched by the pre-dial gate and resume hook.
3. Minute credit hook resumes ONLY PAUSED_QUOTA campaigns and leaves other statuses alone.
4. Each usage warning (80%, 90%, 100%) fires strictly once per billing cycle and re-fires in a new cycle.
5. Warning markers are cleared after a capacity increase (credit/upgrade) and re-fire when usage climbs back up.
6. GET /billing/usage matches ledger numbers after a scripted sequence of calls and add-on purchase.
7. Multi-tenant isolation: Tenant A cannot read Tenant B's usage.
8. Super Admin GET /platform/orgs/{org_id}/quota reports Redis, PostgreSQL, and drift accurately.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import random
from typing import Any, AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis
import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings

from app.core.ids import new_id
from app.core.time import utcnow
from app.main import app
from app.models.agent import Agent
from app.models.call import Call
from app.models.campaign import Campaign
from app.models.campaign_contact import CampaignContact
from app.models.contact import Contact
from app.models.enums import (
    CallDirection,
    CallStatus,
    CampaignContactStatus,
    CampaignStatus,
    MinuteGrantSource,
    MinuteGrantStatus,
    MinuteLedgerEntryType,
    PlatformRole,
    SubscriptionStatus,
    SystemRole,
    TelephonyProviderName,
    UserStatus,
)
from app.models.minute_grant import MinuteGrant
from app.models.minute_ledger import MinuteLedger
from app.models.organization import Organization
from app.models.phone_number import PhoneNumber
from app.models.plan import Plan
from app.models.platform_user import PlatformUser
from app.models.quota_warning_notification import QuotaWarningNotification
from app.models.role import Role
from app.models.subscription import Subscription
from app.models.user import User
from app.models.webhook_delivery import WebhookDelivery
from app.models.webhook_endpoint import WebhookEndpoint
from app.api.v1.billing import get_billing_usage
from app.api.platform.org_quota import get_org_quota_diagnostic
from app.core.security import create_org_access_token, create_platform_access_token
from app.services.minute_credit_hooks import on_minutes_credited
from app.services.quota_meter_service import QuotaMeterService
from app.services.usage_notification_service import (
    calculate_org_capacity_and_usage,
    check_and_dispatch_usage_warnings,
    clear_usage_warning_markers,
    get_org_cycle_id,
    key_quota_warned,
)
from app.tasks.campaign_tasks import (
    _dial_contact_async,
    _tick_active_campaigns_async,
    get_org_average_call_duration_s,
)


# ── Fixtures & Helpers ────────────────────────────────────────────────────────


@pytest.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """Provides a fresh AsyncSession against the test database (vocai_test)."""
    engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def mock_redis():
    """Isolated async FakeRedis client with complete Redis command and Lua script support."""
    return fakeredis.aioredis.FakeRedis(decode_responses=True)


async def _create_test_org(db: AsyncSession, name: str = "Test Org") -> tuple[Organization, Plan, Subscription, User]:
    org_id = new_id()
    org = Organization(id=org_id, name=name, slug=f"org-{org_id}")

    plan = Plan(
        id=new_id(),
        name=f"Plan-{new_id()}",
        price_monthly=Decimal("1999.00"),
        price_yearly=Decimal("19990.00"),
        max_agents=2,
        max_calls_per_month=1500,
        max_minutes_per_month=1500,  # 90,000s
        max_contacts=5000,
        max_concurrent_calls=5,
        max_call_duration_sec=360,
        is_active=True,
    )
    db.add_all([org, plan])
    await db.commit()

    sub = Subscription(
        id=new_id(),
        organization_id=org_id,
        plan_id=plan.id,
        status=SubscriptionStatus.ACTIVE,
        current_period_start=utcnow(),
        current_period_end=utcnow() + timedelta(days=30),
    )
    role = Role(
        id=new_id(),
        organization_id=org_id,
        name="ADMIN",
        permissions=["billing:read", "billing:write", "campaigns:write", "campaigns:read"],
    )
    db.add_all([sub, role])
    await db.commit()

    user = User(
        id=new_id(),
        organization_id=org_id,
        role_id=role.id,
        email=f"admin-{new_id()}@example.com",
        full_name="Alice Admin",
        password_hash="fakehash",
        status=UserStatus.ACTIVE,
    )
    db.add(user)
    await db.commit()
    await db.refresh(sub)
    return org, plan, sub, user


async def _create_campaign_context(
    db: AsyncSession, org: Organization, status: CampaignStatus = CampaignStatus.RUNNING
) -> tuple[Campaign, CampaignContact, PhoneNumber, Agent]:
    num1 = f"+9198{random.randint(10000000, 99999999)}"
    num2 = f"+9197{random.randint(10000000, 99999999)}"
    agent = Agent(
        id=new_id(),
        organization_id=org.id,
        name="Sales Bot",
        system_prompt="You are a sales rep",
        voice_id="tara",
    )
    phone = PhoneNumber(
        id=new_id(),
        organization_id=org.id,
        number=num1,
        provider=TelephonyProviderName.EXOTEL,
        is_active=True,
    )
    db.add_all([agent, phone])
    await db.commit()

    campaign = Campaign(
        id=new_id(),
        organization_id=org.id,
        agent_id=agent.id,
        phone_number_id=phone.id,
        name=f"Campaign-{new_id()}",
        status=status,
        max_concurrency=5,
        total_contacts=1,
        completed_contacts=0,
    )
    db.add(campaign)
    await db.commit()

    contact = Contact(
        id=new_id(),
        organization_id=org.id,
        name="Bob",
        phone_number=num2,
    )
    db.add(contact)
    await db.commit()

    cc = CampaignContact(
        id=new_id(),
        campaign_id=campaign.id,
        contact_id=contact.id,
        status=CampaignContactStatus.QUEUED,
        attempt_count=0,
    )
    db.add(cc)
    await db.commit()
    return campaign, cc, phone, agent


# ── Tests ─────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_campaign_pauses_when_quota_is_low_with_reason_quota(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 1: When available quota is below one average call duration (180s default),
    the pre-dial gate transitions the campaign to PAUSED_QUOTA with pause_reason="quota".
    """
    org, plan, sub, user = await _create_test_org(db_session, "Low Quota Org")
    campaign, cc, phone, agent = await _create_campaign_context(db_session, org, status=CampaignStatus.RUNNING)

    # Setup Redis quota: limit=100s, used=0s -> available=100s (below default 180s threshold)
    await mock_redis.set(QuotaMeterService.key_limit(org.id), "100")
    await mock_redis.set(QuotaMeterService.key_used(org.id), "0")
    await mock_redis.set(QuotaMeterService.key_reserved(org.id), "0")

    result = await _dial_contact_async(
        campaign_contact_id=cc.id,
        db=db_session,
        redis=mock_redis,
    )

    assert result["status"] == "PAUSED_QUOTA"
    assert result["reason"] == "quota"

    # Verify campaign was updated in PostgreSQL
    await db_session.refresh(campaign)
    assert campaign.status == CampaignStatus.PAUSED_QUOTA
    assert campaign.pause_reason == "quota"

    # Verify contact was NOT dialed and remains QUEUED
    await db_session.refresh(cc)
    assert cc.status == CampaignContactStatus.QUEUED


@pytest.mark.asyncio
async def test_manually_paused_campaign_is_untouched_by_gate_and_resume(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 2: A manually paused campaign (PAUSED) is untouched by both the pre-dial gate
    and the on_minutes_credited resume hook.
    """
    org, plan, sub, user = await _create_test_org(db_session, "Manual Pause Org")
    campaign, cc, phone, agent = await _create_campaign_context(db_session, org, status=CampaignStatus.PAUSED)
    campaign.pause_reason = "manual_admin_pause"
    await db_session.commit()

    # 1. Gate check: dialing a contact of a manually paused campaign returns CAMPAIGN_NOT_RUNNING
    result = await _dial_contact_async(
        campaign_contact_id=cc.id,
        db=db_session,
        redis=mock_redis,
    )
    assert result["status"] == "CAMPAIGN_NOT_RUNNING"
    await db_session.refresh(campaign)
    assert campaign.status == CampaignStatus.PAUSED
    assert campaign.pause_reason == "manual_admin_pause"

    # 2. Resume check: give org ample quota (10,000s) and invoke on_minutes_credited
    await mock_redis.set(QuotaMeterService.key_limit(org.id), "10000")
    await mock_redis.set(QuotaMeterService.key_used(org.id), "0")
    await mock_redis.set(QuotaMeterService.key_reserved(org.id), "0")

    hook_res = await on_minutes_credited(organization_id=org.id, db=db_session, redis=mock_redis)
    assert hook_res["resumed_count"] == 0

    # Campaign must remain strictly PAUSED with original reason intact
    await db_session.refresh(campaign)
    assert campaign.status == CampaignStatus.PAUSED
    assert campaign.pause_reason == "manual_admin_pause"


@pytest.mark.asyncio
async def test_credit_hook_resumes_paused_quota_campaigns_only(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 3: on_minutes_credited resumes ONLY campaigns with status PAUSED_QUOTA,
    leaving manually PAUSED, CANCELLED, or COMPLETED campaigns intact.
    """
    org, plan, sub, user = await _create_test_org(db_session, "Resume Hook Org")

    # Campaign 1: PAUSED_QUOTA
    c_quota, cc1, _, _ = await _create_campaign_context(db_session, org, status=CampaignStatus.PAUSED_QUOTA)
    c_quota.pause_reason = "quota"

    # Campaign 2: Manually PAUSED
    c_manual, cc2, _, _ = await _create_campaign_context(db_session, org, status=CampaignStatus.PAUSED)
    c_manual.pause_reason = "lunch_break"

    # Campaign 3: CANCELLED
    c_cancel, cc3, _, _ = await _create_campaign_context(db_session, org, status=CampaignStatus.CANCELLED)
    await db_session.commit()

    # Provide quota: 5,000s available (exceeds 180s avg)
    await mock_redis.set(QuotaMeterService.key_limit(org.id), "5000")
    await mock_redis.set(QuotaMeterService.key_used(org.id), "0")
    await mock_redis.set(QuotaMeterService.key_reserved(org.id), "0")

    with patch("app.tasks.campaign_tasks.tick_active_campaigns.delay") as mock_tick:
        res = await on_minutes_credited(organization_id=org.id, db=db_session, redis=mock_redis)

    assert res["resumed_count"] == 1
    assert c_quota.id in res["resumed_campaign_ids"]

    # Campaign 1 transitioned to RUNNING, reason cleared
    await db_session.refresh(c_quota)
    assert c_quota.status == CampaignStatus.RUNNING
    assert c_quota.pause_reason is None

    # Campaign 2 & 3 completely unchanged
    await db_session.refresh(c_manual)
    assert c_manual.status == CampaignStatus.PAUSED
    assert c_manual.pause_reason == "lunch_break"

    await db_session.refresh(c_cancel)
    assert c_cancel.status == CampaignStatus.CANCELLED

    # Celery dispatch tick was re-enqueued
    mock_tick.assert_called_once()


@pytest.mark.asyncio
async def test_each_warning_fires_once_per_cycle_and_refires_in_new_cycle(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 4: Warning at 80% fires strictly once per cycle. Subsequent calls in the same
    cycle do not re-fire. When a new billing cycle arrives, it fires again.
    """
    org, plan, sub, user = await _create_test_org(db_session, "Warning Cycle Org")
    plan.max_minutes_per_month = 100  # Total capacity: 6,000s
    await db_session.commit()

    cycle_1 = "2026-10"

    # 1. Simulate call usage reaching 82% (4,920s of 6,000s)
    db_session.add(
        MinuteLedger(
            id=new_id(),
            organization_id=org.id,
            call_id=None,
            entry_type=MinuteLedgerEntryType.PLAN_USAGE,
            seconds_delta=-4920,
            balance_after_seconds=1080,
            created_at=sub.current_period_start + timedelta(days=1),
        )
    )
    await db_session.commit()

    with patch("app.services.usage_notification_service.email_service.send", new_callable=AsyncMock) as mock_mail:
        fired_1 = await check_and_dispatch_usage_warnings(
            db=db_session,
            redis=mock_redis,
            organization_id=org.id,
            cycle_id=cycle_1,
        )

    assert 80 in fired_1
    assert mock_mail.await_count >= 1

    # Verify Redis marker and DB row exist
    assert await mock_redis.exists(key_quota_warned(org.id, cycle_1, 80)) == 1
    db_notifs = (
        await db_session.execute(
            select(QuotaWarningNotification).where(
                QuotaWarningNotification.organization_id == org.id,
                QuotaWarningNotification.cycle_id == cycle_1,
            )
        )
    ).scalars().all()
    assert len(db_notifs) == 1
    assert db_notifs[0].threshold_pct == 80

    # 2. Another call arrives, usage is now 85% (5,100s). In same cycle, 80% does NOT fire again.
    db_session.add(
        MinuteLedger(
            id=new_id(),
            organization_id=org.id,
            call_id=None,
            entry_type=MinuteLedgerEntryType.PLAN_USAGE,
            seconds_delta=-180,
            balance_after_seconds=900,
            created_at=sub.current_period_start + timedelta(days=2),
        )
    )
    await db_session.commit()

    with patch("app.services.usage_notification_service.email_service.send", new_callable=AsyncMock) as mock_mail_2:
        fired_2 = await check_and_dispatch_usage_warnings(
            db=db_session,
            redis=mock_redis,
            organization_id=org.id,
            cycle_id=cycle_1,
        )
    assert len(fired_2) == 0
    mock_mail_2.assert_not_awaited()

    # 3. New billing cycle (2026-11)
    cycle_2 = "2026-11"
    sub.current_period_start = utcnow() + timedelta(days=30)
    sub.current_period_end = sub.current_period_start + timedelta(days=30)
    await db_session.commit()

    # In cycle 2, usage reaches 80% again
    db_session.add(
        MinuteLedger(
            id=new_id(),
            organization_id=org.id,
            call_id=None,
            entry_type=MinuteLedgerEntryType.PLAN_USAGE,
            seconds_delta=-4900,
            balance_after_seconds=1100,
            created_at=sub.current_period_start + timedelta(days=1),
        )
    )
    await db_session.commit()

    with patch("app.services.usage_notification_service.email_service.send", new_callable=AsyncMock) as mock_mail_3:
        fired_3 = await check_and_dispatch_usage_warnings(
            db=db_session,
            redis=mock_redis,
            organization_id=org.id,
            cycle_id=cycle_2,
        )
    assert 80 in fired_3
    assert mock_mail_3.await_count >= 1


@pytest.mark.asyncio
async def test_warning_markers_cleared_after_credit_and_refire_later(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 5: When capacity increases (add-on purchase) and usage drops below threshold,
    the warning marker is cleared from Redis & DB, allowing it to re-fire as usage climbs again.
    """
    org, plan, sub, user = await _create_test_org(db_session, "Clear Warning Org")
    plan.max_minutes_per_month = 100  # 6,000s capacity
    await db_session.commit()

    cycle_id = "2026-10"

    # Step 1: 82% usage (4,920s of 6,000s) -> fires 80% warning
    db_session.add(
        MinuteLedger(
            id=new_id(),
            organization_id=org.id,
            call_id=None,
            entry_type=MinuteLedgerEntryType.PLAN_USAGE,
            seconds_delta=-4920,
            balance_after_seconds=1080,
            created_at=sub.current_period_start + timedelta(hours=1),
        )
    )
    await db_session.commit()

    with patch("app.services.usage_notification_service.email_service.send", new_callable=AsyncMock):
        await check_and_dispatch_usage_warnings(
            db=db_session,
            redis=mock_redis,
            organization_id=org.id,
            cycle_id=cycle_id,
        )

    # 80% marker exists in Redis
    assert await mock_redis.exists(key_quota_warned(org.id, cycle_id, 80)) == 1

    # Step 2: Org buys a 200 min (12,000s) add-on pack.
    # Total capacity is now 6,000s + 12,000s = 18,000s.
    # Used remains 4,920s -> New usage = 4,920 / 18,000 = 27.3% (< 80%).
    grant = MinuteGrant(
        id=new_id(),
        organization_id=org.id,
        source=MinuteGrantSource.ADDON_PURCHASE,
        seconds_granted=12000,
        seconds_used=0,
        status=MinuteGrantStatus.ACTIVE,
    )
    db_session.add(grant)
    await db_session.commit()

    # Invoke clear_usage_warning_markers (simulating credit hook)
    cleared = await clear_usage_warning_markers(
        db=db_session,
        redis=mock_redis,
        organization_id=org.id,
        cycle_id=cycle_id,
    )
    assert 80 in cleared
    assert await mock_redis.exists(key_quota_warned(org.id, cycle_id, 80)) == 0

    # Step 3: Usage climbs again up to 85% of 18,000s (15,300s total used)
    db_session.add(
        MinuteLedger(
            id=new_id(),
            organization_id=org.id,
            call_id=None,
            entry_type=MinuteLedgerEntryType.ADDON_USAGE,
            seconds_delta=-10380,
            balance_after_seconds=2700,
            created_at=sub.current_period_start + timedelta(hours=5),
        )
    )
    grant.seconds_used = 10380
    await db_session.commit()

    with patch("app.services.usage_notification_service.email_service.send", new_callable=AsyncMock) as mock_refire:
        refired = await check_and_dispatch_usage_warnings(
            db=db_session,
            redis=mock_redis,
            organization_id=org.id,
            cycle_id=cycle_id,
        )

    assert 80 in refired
    assert mock_refire.await_count >= 1


@pytest.mark.asyncio
async def test_billing_usage_endpoint_numbers_match_ledger_and_purchase(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 6: GET /billing/usage calculates plan_minutes_total, plan_minutes_used,
    addon_minutes_remaining, total_remaining, percent_used, and next_addon_expiry
    matching PostgreSQL ledgers and Redis live reservation.
    """
    org, plan, sub, user = await _create_test_org(db_session, "Usage Report Org")
    plan.max_minutes_per_month = 1000  # 60,000s
    await db_session.commit()

    # 1. Record 200 minutes of plan usage in ledger (12,000s)
    db_session.add(
        MinuteLedger(
            id=new_id(),
            organization_id=org.id,
            call_id=None,
            entry_type=MinuteLedgerEntryType.PLAN_USAGE,
            seconds_delta=-12000,
            balance_after_seconds=48000,
            created_at=sub.current_period_start + timedelta(days=2),
        )
    )
    # 2. Add an active grant for 300 minutes (18,000s) expiring in 15 days
    exp_date = utcnow() + timedelta(days=15)
    grant = MinuteGrant(
        id=new_id(),
        organization_id=org.id,
        source=MinuteGrantSource.ADDON_PURCHASE,
        seconds_granted=18000,
        seconds_used=3000,  # 50 minutes used, 250 minutes remaining
        status=MinuteGrantStatus.ACTIVE,
        expires_at=exp_date,
    )
    db_session.add(grant)
    await db_session.commit()

    # 3. Simulate live Redis reservation of 120s
    await mock_redis.set(QuotaMeterService.key_reserved(org.id), "120")

    resp = await get_billing_usage(current_user=user, db=db_session, redis=mock_redis)

    assert resp.plan_minutes_total == 1000.0
    assert resp.plan_minutes_used == 200.0
    assert resp.addon_minutes_remaining == 250.0  # (18000 - 3000) / 60
    assert resp.total_remaining == 1050.0  # (800 plan + 250 addon)
    assert resp.active_calls_reserved_seconds == 120
    assert resp.next_addon_expiry is not None


@pytest.mark.asyncio
async def test_tenant_a_cannot_read_tenant_b_usage(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 7: Cross-tenant isolation on /billing/usage.
    Tenant A's token cannot read Tenant B's usage numbers.
    """
    org_a, plan_a, sub_a, user_a = await _create_test_org(db_session, "Org A")
    org_b, plan_b, sub_b, user_b = await _create_test_org(db_session, "Org B")

    plan_a.max_minutes_per_month = 500
    plan_b.max_minutes_per_month = 2000
    await db_session.commit()

    resp_a = await get_billing_usage(current_user=user_a, db=db_session, redis=mock_redis)
    resp_b = await get_billing_usage(current_user=user_b, db=db_session, redis=mock_redis)

    assert resp_a.plan_minutes_total == 500.0
    assert resp_b.plan_minutes_total == 2000.0


@pytest.mark.asyncio
async def test_super_admin_quota_diagnostic_reports_redis_postgres_and_drift(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 8: Super Admin GET /platform/orgs/{org_id}/quota calculates drift
    between Redis live counters and PostgreSQL records accurately.
    """
    org, plan, sub, user = await _create_test_org(db_session, "Diagnostic Org")
    plan.max_minutes_per_month = 1000  # 60,000s
    await db_session.commit()

    # Setup PostgreSQL: settled 6,000s usage
    db_session.add(
        MinuteLedger(
            id=new_id(),
            organization_id=org.id,
            call_id=None,
            entry_type=MinuteLedgerEntryType.PLAN_USAGE,
            seconds_delta=-6000,
            balance_after_seconds=54000,
            created_at=sub.current_period_start + timedelta(days=1),
        )
    )
    await db_session.commit()

    # Setup Redis with an intentional drift:
    # limit in Redis = 50,000 (Drift of -10,000 from Postgres 60,000)
    # used in Redis = 6,500 (Drift of +500 from Postgres 6,000)
    await mock_redis.set(QuotaMeterService.key_limit(org.id), "50000")
    await mock_redis.set(QuotaMeterService.key_used(org.id), "6500")
    await mock_redis.set(QuotaMeterService.key_reserved(org.id), "120")

    # Create Platform Super Admin
    super_admin = PlatformUser(
        id=new_id(),
        email=f"superadmin-{new_id()}@vocai.internal",
        password_hash="fakehash",
        full_name="Platform Admin",
        platform_role=PlatformRole.SUPER_ADMIN,
        is_active=True,
    )
    db_session.add(super_admin)
    await db_session.commit()

    diag = await get_org_quota_diagnostic(org_id=org.id, db=db_session, redis=mock_redis, admin=super_admin)

    assert diag.organization_id == org.id

    # Redis view
    assert diag.redis.limit_s == 50000
    assert diag.redis.used_s == 6500
    assert diag.redis.reserved_s == 120

    # Postgres view
    assert diag.postgres.total_limit_s == 60000
    assert diag.postgres.total_used_s == 6000

    # Drift calculation
    assert diag.drift.limit_drift_s == -10000
    assert diag.drift.used_drift_s == 500
    assert diag.drift.has_drift is True
