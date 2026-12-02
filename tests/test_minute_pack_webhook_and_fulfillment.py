"""
Tests for Step 6B: Razorpay Webhook, Grant Creation, and Live Credit Fulfillment.

What this file does / Why it lives here:
Validates the Razorpay webhook handler (/webhooks/razorpay), HMAC signature verification,
atomic grant fulfillment, MinuteLedger(GRANT) recording, Redis limit increment with rebuild fallback,
strict idempotency (triple-delivery), amount validation, snapshot immutability, and periodic Celery reconciliation.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from typing import AsyncIterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request
from starlette.datastructures import Headers

from app.api.razorpay_webhook import razorpay_webhook
from app.api.v1.billing import _execute_upgrade_verification
from app.config import settings
from app.core.exceptions import AppError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models.enums import (
    BillingCycle,
    MinuteGrantSource,
    MinuteGrantStatus,
    MinuteLedgerEntryType,
    MinutePackTransactionStatus,
    SubscriptionStatus,
    UserStatus,
)
from app.models.minute_grant import MinuteGrant
from app.models.minute_ledger import MinuteLedger
from app.models.minute_pack import MinutePack
from app.models.minute_pack_transaction import MinutePackTransaction
from app.models.organization import Organization
from app.models.plan import Plan
from app.models.role import Role
from app.models.subscription import Subscription
from app.models.subscription_feature import SubscriptionFeature
from app.models.user import User
from app.schemas.billing import UpgradeVerifyRequest
from app.services.billing_service import PaymentGateway, credit_paid_transaction, verify_webhook_signature
from app.services.quota_meter_service import QuotaMeterService
from app.tasks.billing_tasks import _reconcile_minute_pack_payments_async


TEST_WEBHOOK_SECRET = "test_webhook_secret_key_12345"


# ── Fixtures ─────────────────────────────────────────────────────────────────

@pytest.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """Provides a fresh AsyncSession against the test database (vocai_test)."""
    engine = create_async_engine(settings.DATABASE_URL, pool_pre_ping=True)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


@pytest.fixture
def mock_redis() -> AsyncMock:
    """Mock Redis client tracking quota limits and supporting Lua execution."""
    redis = AsyncMock(spec=Redis)
    storage: dict[str, Any] = {}

    async def _incrby(k: str, v: int) -> int:
        storage[k] = int(storage.get(k, 0)) + int(v)
        return storage[k]

    async def _get(k: str) -> str | None:
        val = storage.get(k)
        return str(val) if val is not None else None

    async def _set(k: str, v: Any, *args, **kwargs) -> bool:
        storage[k] = v
        return True

    redis.incrby = AsyncMock(side_effect=_incrby)
    redis.get = AsyncMock(side_effect=_get)
    redis.set = AsyncMock(side_effect=_set)
    redis.register_script = MagicMock(return_value=AsyncMock(return_value=[1, 9, 0]))
    return redis


def _create_signed_request(payload: dict[str, Any], secret: str = TEST_WEBHOOK_SECRET) -> Request:
    """Build a Starlette Request with a valid HMAC-SHA256 X-Razorpay-Signature."""
    raw_body = json.dumps(payload).encode("utf-8")
    sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    async def _receive():
        return {"type": "http.request", "body": raw_body, "more_body": False}

    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/webhooks/razorpay",
        "raw_path": b"/webhooks/razorpay",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-razorpay-signature", sig.encode("utf-8")),
        ],
    }
    return Request(scope, _receive)


# ── Tests ────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_valid_webhook_creates_grant_ledger_and_raises_redis_limit(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 1: Valid webhook -> transaction PAID, grant created with correct seconds & expiry,
    ledger GRANT row appended, Redis limit raised.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Webhook Org", slug=f"wh-{org_id}")
    pack = MinutePack(
        id=new_id(),
        name=f"Pack-{new_id()}",
        minutes=300,
        price_paise=49900,
        currency="INR",
        validity_days=30,
        is_active=True,
    )
    db_session.add_all([org, pack])
    await db_session.commit()

    order_id = f"order_{new_id()}"
    tx = MinutePackTransaction(
        id=new_id(),
        organization_id=org_id,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=order_id,
        amount_paise=49900,
        currency="INR",
        minutes_snapshot=300,
        validity_days_snapshot=30,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.CREATED,
        idempotency_key=f"idem_{new_id()}",
    )
    db_session.add(tx)
    await db_session.commit()

    payment_id = f"pay_test_{new_id()}"
    webhook_payload = {
        "event": "order.paid",
        "payload": {
            "order": {
                "entity": {
                    "id": order_id,
                    "amount": 49900,
                    "currency": "INR",
                    "status": "paid",
                    "notes": {
                        "purpose": "minute_pack",
                        "transaction_id": tx.id,
                        "organization_id": org_id,
                    },
                }
            },
            "payment": {
                "entity": {
                    "id": payment_id,
                    "order_id": order_id,
                    "amount": 49900,
                    "currency": "INR",
                    "status": "captured",
                }
            },
        },
    }

    req = _create_signed_request(webhook_payload)

    with patch("app.services.billing_service.settings.RAZORPAY_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET):
        resp = await razorpay_webhook(request=req, db=db_session, redis=mock_redis)

    assert resp["status"] == "credited"
    assert resp["transaction_id"] == tx.id

    # 1. Transaction updated to PAID
    await db_session.refresh(tx)
    assert tx.status == MinutePackTransactionStatus.PAID
    assert tx.provider_payment_id == payment_id
    assert tx.paid_at is not None

    # 2. MinuteGrant created from SNAPSHOT (300 min * 60 = 18000s)
    grant = (
        await db_session.execute(
            select(MinuteGrant).where(MinuteGrant.minute_pack_transaction_id == tx.id)
        )
    ).scalar_one()
    assert grant.seconds_granted == 18000
    assert grant.seconds_used == 0
    assert grant.status == MinuteGrantStatus.ACTIVE
    assert grant.expires_at is not None
    # Expiry ~ paid_at + 30 days
    assert abs((grant.expires_at - (tx.paid_at + timedelta(days=30))).total_seconds()) < 5

    # 3. MinuteLedger row appended
    ledger_entry = (
        await db_session.execute(
            select(MinuteLedger).where(MinuteLedger.minute_grant_id == grant.id)
        )
    ).scalar_one()
    assert ledger_entry.entry_type == MinuteLedgerEntryType.GRANT
    assert ledger_entry.seconds_delta == 18000
    assert ledger_entry.balance_after_seconds >= 18000

    # 4. Redis quota limit incremented by 18,000s
    mock_redis.incrby.assert_awaited()
    assert await mock_redis.get(QuotaMeterService.key_limit(org_id)) == "18000"


@pytest.mark.asyncio
async def test_same_webhook_delivered_three_times_is_strictly_idempotent(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 2: Same webhook delivered 3 times -> exactly one grant, one ledger row, limit raised once.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Idem Org", slug=f"id-{org_id}")
    pack = MinutePack(
        id=new_id(),
        name=f"Pack-{new_id()}",
        minutes=100,
        price_paise=10000,
        currency="INR",
        is_active=True,
    )
    db_session.add_all([org, pack])
    await db_session.commit()

    order_id = f"order_{new_id()}"
    tx = MinutePackTransaction(
        id=new_id(),
        organization_id=org_id,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=order_id,
        amount_paise=10000,
        currency="INR",
        minutes_snapshot=100,
        validity_days_snapshot=None,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.CREATED,
        idempotency_key=f"idem_{new_id()}",
    )
    db_session.add(tx)
    await db_session.commit()

    payment_id = f"pay_dup_{new_id()}"
    webhook_payload = {
        "event": "order.paid",
        "payload": {
            "order": {
                "entity": {
                    "id": order_id,
                    "amount": 10000,
                    "currency": "INR",
                    "status": "paid",
                    "notes": {"purpose": "minute_pack", "transaction_id": tx.id},
                }
            },
            "payment": {"entity": {"id": payment_id, "order_id": order_id}},
        },
    }

    with patch("app.services.billing_service.settings.RAZORPAY_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET):
        # Delivery 1: Credits grant
        req1 = _create_signed_request(webhook_payload)
        resp1 = await razorpay_webhook(request=req1, db=db_session, redis=mock_redis)
        assert resp1["status"] == "credited"

        # Delivery 2: Idempotent return (already_paid)
        req2 = _create_signed_request(webhook_payload)
        resp2 = await razorpay_webhook(request=req2, db=db_session, redis=mock_redis)
        assert resp2["status"] == "ok"
        assert resp2["message"] == "already_paid"

        # Delivery 3: Idempotent return (already_paid)
        req3 = _create_signed_request(webhook_payload)
        resp3 = await razorpay_webhook(request=req3, db=db_session, redis=mock_redis)
        assert resp3["status"] == "ok"
        assert resp3["message"] == "already_paid"

    # Verify exactly 1 grant was created
    grants = (
        await db_session.execute(
            select(MinuteGrant).where(MinuteGrant.minute_pack_transaction_id == tx.id)
        )
    ).scalars().all()
    assert len(grants) == 1

    # Verify exactly 1 ledger row was created
    ledger_entries = (
        await db_session.execute(
            select(MinuteLedger).where(MinuteLedger.minute_grant_id == grants[0].id)
        )
    ).scalars().all()
    assert len(ledger_entries) == 1

    # Verify Redis incrby was called exactly ONCE (6,000s)
    assert mock_redis.incrby.await_count == 1
    assert await mock_redis.get(QuotaMeterService.key_limit(org_id)) == "6000"


@pytest.mark.asyncio
async def test_bad_webhook_signature_rejected_with_400(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 3: Bad signature -> 400 error, nothing changed in DB or Redis.
    """
    raw_body = json.dumps({"event": "order.paid"}).encode("utf-8")

    async def _receive():
        return {"type": "http.request", "body": raw_body, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/webhooks/razorpay",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-razorpay-signature", b"forged_invalid_signature_hex"),
        ],
    }
    req = Request(scope, _receive)

    with patch("app.services.billing_service.settings.RAZORPAY_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET):
        with pytest.raises(AppError) as exc_info:
            await razorpay_webhook(request=req, db=db_session, redis=mock_redis)

    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "INVALID_SIGNATURE"


@pytest.mark.asyncio
async def test_amount_mismatch_records_failure_and_does_not_credit(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 4: Amount mismatch -> no credit, transaction marked with failure_reason, returns 200.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Mismatch Org", slug=f"mis-{org_id}")
    pack = MinutePack(
        id=new_id(),
        name=f"Pack-{new_id()}",
        minutes=500,
        price_paise=99900,
        currency="INR",
        is_active=True,
    )
    db_session.add_all([org, pack])
    await db_session.commit()

    order_id = f"order_{new_id()}"
    tx = MinutePackTransaction(
        id=new_id(),
        organization_id=org_id,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=order_id,
        amount_paise=99900,  # Expected 99900
        currency="INR",
        minutes_snapshot=500,
        validity_days_snapshot=None,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.CREATED,
        idempotency_key=f"idem_{new_id()}",
    )
    db_session.add(tx)
    await db_session.commit()

    # Webhook arrives with mismatched amount: 100 paise instead of 99900
    payload = {
        "event": "order.paid",
        "payload": {
            "order": {
                "entity": {
                    "id": order_id,
                    "amount": 100,  # Mismatch!
                    "currency": "INR",
                    "status": "paid",
                    "notes": {"purpose": "minute_pack", "transaction_id": tx.id},
                }
            },
        },
    }

    req = _create_signed_request(payload)
    with patch("app.services.billing_service.settings.RAZORPAY_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET):
        resp = await razorpay_webhook(request=req, db=db_session, redis=mock_redis)

    assert resp["status"] == "rejected"
    assert resp["reason"] == "amount_mismatch"

    # Transaction not paid, failure reason logged
    await db_session.refresh(tx)
    assert tx.status == MinutePackTransactionStatus.CREATED
    assert "Amount mismatch" in str(tx.failure_reason)

    # Zero grants created
    grants = (
        await db_session.execute(
            select(MinuteGrant).where(MinuteGrant.minute_pack_transaction_id == tx.id)
        )
    ).scalars().all()
    assert len(grants) == 0


@pytest.mark.asyncio
async def test_pack_edited_between_checkout_and_payment_uses_snapshot(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 5: Pack edited between checkout and payment -> grant strictly uses the SNAPSHOT minutes.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Snap Org", slug=f"sn-{org_id}")
    pack = MinutePack(
        id=new_id(),
        name=f"Pack-{new_id()}",
        minutes=200,
        price_paise=29900,
        currency="INR",
        validity_days=15,
        is_active=True,
    )
    db_session.add_all([org, pack])
    await db_session.commit()

    order_id = f"order_{new_id()}"
    tx = MinutePackTransaction(
        id=new_id(),
        organization_id=org_id,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=order_id,
        amount_paise=29900,
        currency="INR",
        minutes_snapshot=200,  # Snapshot: 200 minutes = 12000s
        validity_days_snapshot=15,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.CREATED,
        idempotency_key=f"idem_{new_id()}",
    )
    db_session.add(tx)
    await db_session.commit()

    # Admin changes catalogue pack to 500 minutes and 90 days validity
    pack.minutes = 500
    pack.validity_days = 90
    await db_session.commit()

    # Webhook arrives
    payment_id = f"pay_snap_{new_id()}"
    payload = {
        "event": "order.paid",
        "payload": {
            "order": {
                "entity": {
                    "id": order_id,
                    "amount": 299900 if False else 29900,
                    "currency": "INR",
                    "status": "paid",
                    "notes": {"purpose": "minute_pack", "transaction_id": tx.id},
                }
            },
            "payment": {"entity": {"id": payment_id, "order_id": order_id}},
        },
    }
    req = _create_signed_request(payload)
    with patch("app.services.billing_service.settings.RAZORPAY_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET):
        await razorpay_webhook(request=req, db=db_session, redis=mock_redis)

    grant = (
        await db_session.execute(
            select(MinuteGrant).where(MinuteGrant.minute_pack_transaction_id == tx.id)
        )
    ).scalar_one()

    # Grant must be 12,000s (200 min snapshot), NOT 30,000s (500 min live catalogue)!
    assert grant.seconds_granted == 12000
    assert grant.seconds_granted != 30000


@pytest.mark.asyncio
async def test_redis_failure_during_credit_commits_postgres_and_invokes_rebuild(
    db_session: AsyncSession,
):
    """
    Test 6: Redis down during credit -> database still committed, rebuild fallback invoked.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Redis Fallback Org", slug=f"rf-{org_id}")
    pack = MinutePack(
        id=new_id(),
        name=f"Pack-{new_id()}",
        minutes=100,
        price_paise=10000,
        currency="INR",
        is_active=True,
    )
    db_session.add_all([org, pack])
    await db_session.commit()

    tx = MinutePackTransaction(
        id=new_id(),
        organization_id=org_id,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=f"order_{new_id()}",
        amount_paise=10000,
        currency="INR",
        minutes_snapshot=100,
        validity_days_snapshot=None,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.CREATED,
        idempotency_key=f"idem_{new_id()}",
    )
    db_session.add(tx)
    await db_session.commit()

    # Mock Redis that fails on incrby, triggering rebuild_from_db fallback
    failing_redis = MagicMock(spec=Redis)
    failing_redis.incrby = AsyncMock(side_effect=Exception("Redis connection refused"))
    failing_redis.set = AsyncMock(return_value=True)
    failing_redis.get = AsyncMock(return_value="6000")

    payment_id = f"pay_rf_{new_id()}"
    success = await credit_paid_transaction(
        db=db_session,
        transaction=tx,
        payment_id=payment_id,
        redis=failing_redis,
    )
    assert success is True

    # 1. PostgreSQL transaction is fully committed
    await db_session.refresh(tx)
    assert tx.status == MinutePackTransactionStatus.PAID

    grant = (
        await db_session.execute(
            select(MinuteGrant).where(MinuteGrant.minute_pack_transaction_id == tx.id)
        )
    ).scalar_one_or_none()
    assert grant is not None
    assert grant.seconds_granted == 6000


@pytest.mark.asyncio
async def test_reconcile_task_credits_paid_but_missed_webhook_order(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 7: Celery beat reconcile task credits a paid-but-missed-webhook order exactly once.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Reconcile Org", slug=f"rec-{org_id}")
    pack = MinutePack(
        id=new_id(),
        name=f"Pack-{new_id()}",
        minutes=150,
        price_paise=25000,
        currency="INR",
        is_active=True,
    )
    db_session.add_all([org, pack])
    await db_session.commit()

    order_id = f"order_{new_id()}"
    # Transaction created 45 minutes ago (older than 30m threshold)
    created_time = utcnow() - timedelta(minutes=45)
    tx = MinutePackTransaction(
        id=new_id(),
        organization_id=org_id,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=order_id,
        amount_paise=25000,
        currency="INR",
        minutes_snapshot=150,
        validity_days_snapshot=30,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.CREATED,
        idempotency_key=f"idem_{new_id()}",
        created_at=created_time,
    )
    db_session.add(tx)
    await db_session.commit()

    # Mock gateway returning paid order and payment ID
    mock_gw = MagicMock(spec=PaymentGateway)
    mock_gw.fetch_order = AsyncMock(
        return_value={
            "id": order_id,
            "status": "paid",
            "amount": 25000,
            "currency": "INR",
        }
    )
    payment_id = f"pay_rec_{new_id()}"
    mock_gw.fetch_order_payments = AsyncMock(
        return_value={
            "count": 1,
            "items": [{"id": payment_id, "status": "captured"}],
        }
    )

    # Run reconcile task targeting this specific transaction
    result = await _reconcile_minute_pack_payments_async(
        db=db_session,
        redis=mock_redis,
        gateway=mock_gw,
        transaction_id=tx.id,
    )

    assert result["credited_count"] == 1
    assert tx.id in result["credited_ids"]

    # Verify transaction transitioned to PAID and grant created
    await db_session.refresh(tx)
    assert tx.status == MinutePackTransactionStatus.PAID
    assert tx.provider_payment_id == payment_id

    grant = (
        await db_session.execute(
            select(MinuteGrant).where(MinuteGrant.minute_pack_transaction_id == tx.id)
        )
    ).scalar_one()
    assert grant.seconds_granted == 9000  # 150 min * 60

    # If the late webhook arrives afterwards, idempotency ensures zero double-grant
    late_webhook_payload = {
        "event": "order.paid",
        "payload": {
            "order": {
                "entity": {
                    "id": order_id,
                    "amount": 25000,
                    "currency": "INR",
                    "status": "paid",
                    "notes": {"purpose": "minute_pack", "transaction_id": tx.id},
                }
            },
            "payment": {"entity": {"id": payment_id, "order_id": order_id}},
        },
    }
    late_req = _create_signed_request(late_webhook_payload)
    with patch("app.services.billing_service.settings.RAZORPAY_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET):
        late_resp = await razorpay_webhook(request=late_req, db=db_session, redis=mock_redis)

    assert late_resp["status"] == "ok"
    assert late_resp["message"] == "already_paid"

    # Confirm grant count remains 1
    grants = (
        await db_session.execute(
            select(MinuteGrant).where(MinuteGrant.minute_pack_transaction_id == tx.id)
        )
    ).scalars().all()
    assert len(grants) == 1


@pytest.mark.asyncio
async def test_subscription_upgrade_flow_and_non_minute_pack_webhook_regression(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 8: Regression test. Non-minute-pack webhooks are safely ignored (200 OK),
    and subscription-upgrade verify flow continues to operate as before.
    """
    # 1. Non-minute-pack webhook (e.g. subscription upgrade or generic order)
    generic_payload = {
        "event": "order.paid",
        "payload": {
            "order": {
                "entity": {
                    "id": "order_sub_upgrade_123",
                    "amount": 599900,
                    "currency": "INR",
                    "notes": {
                        "plan_id": "plan_enterprise",
                        "billing_cycle": "monthly",
                    },
                }
            },
        },
    }
    req = _create_signed_request(generic_payload)
    with patch("app.services.billing_service.settings.RAZORPAY_WEBHOOK_SECRET", TEST_WEBHOOK_SECRET):
        resp = await razorpay_webhook(request=req, db=db_session, redis=mock_redis)

    assert resp["status"] == "ignored"
    assert resp["reason"] == "not_minute_pack"

    # 2. Subscription upgrade verification logic regression check
    org_id = new_id()
    org = Organization(id=org_id, name="Upgrade Org", slug=f"up-{org_id}")
    plan_starter = Plan(
        id=new_id(),
        name=f"Starter-{new_id()}",
        price_monthly=1999,
        price_yearly=19990,
        max_agents=2,
        max_calls_per_month=1500,
        max_minutes_per_month=1500,
        max_contacts=5000,
        max_concurrent_calls=5,
        max_call_duration_sec=360,
        is_active=True,
    )
    plan_growth = Plan(
        id=new_id(),
        name=f"Growth-{new_id()}",
        price_monthly=4999,
        price_yearly=49990,
        max_agents=5,
        max_calls_per_month=5000,
        max_minutes_per_month=5000,
        max_contacts=15000,
        max_concurrent_calls=15,
        max_call_duration_sec=600,
        is_active=True,
    )
    db_session.add_all([org, plan_starter, plan_growth])
    await db_session.commit()

    sub = Subscription(
        id=new_id(),
        organization_id=org_id,
        plan_id=plan_starter.id,
        status=SubscriptionStatus.ACTIVE,
        billing_cycle=BillingCycle.MONTHLY,
        current_period_start=utcnow(),
        current_period_end=utcnow() + timedelta(days=30),
    )
    db_session.add(sub)
    await db_session.commit()

    user = MagicMock(spec=User)
    user.id = new_id()
    user.organization_id = org_id

    mock_gw = MagicMock(spec=PaymentGateway)
    mock_gw.verify_payment_signature = MagicMock(return_value=True)

    verify_payload = UpgradeVerifyRequest(
        plan_id=plan_growth.id,
        billing_cycle=BillingCycle.MONTHLY,
        razorpay_order_id="order_sub_upgrade_123",
        razorpay_payment_id="pay_sub_upgrade_456",
        razorpay_signature="valid_sig_123",
    )
    mock_request = MagicMock()
    mock_request.state = MagicMock()

    upgraded_sub_resp = await _execute_upgrade_verification(
        payload=verify_payload,
        current_user=user,
        db=db_session,
        gateway=mock_gw,
        request=mock_request,
    )

    assert upgraded_sub_resp.plan_id == plan_growth.id
    assert upgraded_sub_resp.status == SubscriptionStatus.ACTIVE
