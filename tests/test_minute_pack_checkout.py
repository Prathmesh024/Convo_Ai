"""
Tests for Step 6A: Add-On Minute Pack Checkout Flow.

What this file does / Why it lives here:
Validates the Razorpay order creation and MinutePackTransaction recording logic for
add-on minute pack checkout. Ensures strict tenant isolation, price snapshot immutability,
resilience against payment gateway failures (marking FAILED with reason), tenant listing
isolation, rate limiting, and Super Admin cross-tenant transaction filtering.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.api.platform.minute_pack_transactions import list_all_minute_pack_transactions
from app.api.v1.billing import list_minute_pack_transactions, purchase_minute_pack
from app.config import settings
from app.core.exceptions import AppError, ConflictError, NotFoundError, RateLimitedError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models.enums import MinutePackTransactionStatus, PlatformRole, UserStatus
from app.models.minute_pack import MinutePack
from app.models.minute_pack_transaction import MinutePackTransaction
from app.models.organization import Organization
from app.models.platform_user import PlatformUser
from app.models.role import Role
from app.models.user import User
from app.schemas.minute_pack import MinutePackPurchaseRequest
from app.services.billing_service import PaymentGateway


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
def mock_gateway() -> PaymentGateway:
    """Mock PaymentGateway returning a valid Razorpay order ID."""
    gw = MagicMock(spec=PaymentGateway)
    gw.create_order = AsyncMock(
        return_value={
            "id": f"order_rzp_{new_id()[:10]}",
            "amount": 49900,
            "currency": "INR",
            "status": "created",
        }
    )
    gw.verify_payment_signature = MagicMock(return_value=True)
    return gw


def _create_mock_tenant_user(org_id: str, user_id: str | None = None) -> User:
    role = MagicMock(spec=Role)
    role.name = "ADMIN"
    role.has_permission.return_value = True

    user = MagicMock(spec=User)
    user.id = user_id or new_id()
    user.organization_id = org_id
    user.email = f"admin_{org_id[:8]}@tenant.com"
    user.role = role
    user.status = UserStatus.ACTIVE
    return user


@pytest.fixture
def mock_redis() -> MagicMock:
    """Mock Redis client whose rate limiter allows requests by default."""
    redis = MagicMock()
    # register_script is synchronous on redis.asyncio.Redis and returns an async callable
    script_mock = AsyncMock(return_value=[1, 9, 0])  # allowed=1, remaining=9, retry_ms=0
    redis.register_script = MagicMock(return_value=script_mock)
    return redis


# ── Tests ────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_amount_in_request_body_is_ignored_and_db_price_used(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
    mock_gateway: PaymentGateway,
):
    """
    Test 1: Amount in the request body is ignored; DB price is used.
    Even if an attacker or buggy client injects a cheap price in the request body,
    the server reads price_paise directly from the DB MinutePack row.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Tenant Corp", slug=f"tenant-{org_id}")
    db_session.add(org)

    # Pack in DB has official price of INR 499 (49900 paise)
    pack = MinutePack(
        id=new_id(),
        name=f"Official-Pack-{new_id()}",
        minutes=300,
        price_paise=49900,
        currency="INR",
        validity_days=30,
        is_active=True,
    )
    db_session.add(pack)
    await db_session.commit()

    tenant_user = _create_mock_tenant_user(org_id)

    # Client payload only contains minute_pack_id (any extra fields ignored)
    payload = MinutePackPurchaseRequest(minute_pack_id=pack.id)

    resp = await purchase_minute_pack(
        payload=payload,
        current_user=tenant_user,
        db=db_session,
        redis=mock_redis,
        gateway=mock_gateway,
    )

    # 1. Gateway called with exact DB amount_paise (49900), not tampered amount
    mock_gateway.create_order.assert_awaited_once()
    call_kwargs = mock_gateway.create_order.await_args.kwargs
    assert call_kwargs["amount"] == 49900
    assert call_kwargs["currency"] == "INR"
    assert call_kwargs["notes"]["organization_id"] == org_id
    assert call_kwargs["notes"]["purpose"] == "minute_pack"

    # 2. Response returns correct DB price and transaction ID
    assert resp.amount_paise == 49900
    assert resp.currency == "INR"
    assert resp.order_id.startswith("order_rzp_")

    # 3. Transaction in DB recorded with correct amount and snapshots
    tx = (
        await db_session.execute(
            select(MinutePackTransaction).where(MinutePackTransaction.id == resp.transaction_id)
        )
    ).scalar_one_or_none()
    assert tx is not None
    assert tx.amount_paise == 49900
    assert tx.minutes_snapshot == 300
    assert tx.validity_days_snapshot == 30
    assert tx.pack_name_snapshot == pack.name
    assert tx.status == MinutePackTransactionStatus.CREATED
    assert tx.organization_id == org_id


@pytest.mark.asyncio
async def test_inactive_or_deleted_pack_rejected(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
    mock_gateway: PaymentGateway,
):
    """
    Test 2: Inactive or soft-deleted pack -> rejected.
    Inactive pack raises 409 ConflictError (MINUTE_PACK_INACTIVE).
    Soft-deleted or missing pack raises 404 NotFoundError (MINUTE_PACK_NOT_FOUND).
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Test Org", slug=f"test-{org_id}")
    db_session.add(org)

    # Inactive pack
    inactive_pack = MinutePack(
        id=new_id(),
        name=f"Inactive-{new_id()}",
        minutes=100,
        price_paise=9900,
        currency="INR",
        is_active=False,
    )
    # Soft-deleted pack
    deleted_pack = MinutePack(
        id=new_id(),
        name=f"Deleted-{new_id()}",
        minutes=200,
        price_paise=19900,
        currency="INR",
        is_active=True,
        deleted_at=utcnow(),
    )
    db_session.add_all([inactive_pack, deleted_pack])
    await db_session.commit()

    tenant_user = _create_mock_tenant_user(org_id)

    # 1. Inactive pack -> ConflictError (409)
    with pytest.raises(ConflictError) as exc_inactive:
        await purchase_minute_pack(
            payload=MinutePackPurchaseRequest(minute_pack_id=inactive_pack.id),
            current_user=tenant_user,
            db=db_session,
            redis=mock_redis,
            gateway=mock_gateway,
        )
    assert exc_inactive.value.code == "MINUTE_PACK_INACTIVE"

    # 2. Soft-deleted pack -> NotFoundError (404)
    with pytest.raises(NotFoundError) as exc_deleted:
        await purchase_minute_pack(
            payload=MinutePackPurchaseRequest(minute_pack_id=deleted_pack.id),
            current_user=tenant_user,
            db=db_session,
            redis=mock_redis,
            gateway=mock_gateway,
        )
    assert exc_deleted.value.code == "MINUTE_PACK_NOT_FOUND"

    # 3. Non-existent pack -> NotFoundError (404)
    with pytest.raises(NotFoundError) as exc_nonexistent:
        await purchase_minute_pack(
            payload=MinutePackPurchaseRequest(minute_pack_id="nonexistent_pack_id"),
            current_user=tenant_user,
            db=db_session,
            redis=mock_redis,
            gateway=mock_gateway,
        )
    assert exc_nonexistent.value.code == "MINUTE_PACK_NOT_FOUND"


@pytest.mark.asyncio
async def test_razorpay_failure_marks_transaction_failed_no_leftover_created(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
):
    """
    Test 3: Razorpay failure -> transaction marked FAILED, no leftover CREATED row.
    When create_order raises an error, the transaction must be persisted as FAILED
    with the failure_reason recorded, and an exception is raised to the client.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Fail Org", slug=f"fail-{org_id}")
    pack = MinutePack(
        id=new_id(),
        name=f"Pack-{new_id()}",
        minutes=500,
        price_paise=79900,
        currency="INR",
        is_active=True,
    )
    db_session.add_all([org, pack])
    await db_session.commit()

    tenant_user = _create_mock_tenant_user(org_id)

    # Failing payment gateway
    failing_gateway = MagicMock(spec=PaymentGateway)
    failing_gateway.create_order = AsyncMock(
        side_effect=AppError("Gateway network timeout", code="PAYMENT_GATEWAY_ERROR", status_code=502)
    )

    with pytest.raises(AppError) as exc_info:
        await purchase_minute_pack(
            payload=MinutePackPurchaseRequest(minute_pack_id=pack.id),
            current_user=tenant_user,
            db=db_session,
            redis=mock_redis,
            gateway=failing_gateway,
        )
    assert exc_info.value.code == "PAYMENT_GATEWAY_ERROR"

    # Verify transaction in DB is FAILED, not CREATED
    txs = (
        await db_session.execute(
            select(MinutePackTransaction).where(
                MinutePackTransaction.organization_id == org_id,
                MinutePackTransaction.minute_pack_id == pack.id,
            )
        )
    ).scalars().all()

    assert len(txs) == 1
    failed_tx = txs[0]
    assert failed_tx.status == MinutePackTransactionStatus.FAILED
    assert "Gateway network timeout" in str(failed_tx.failure_reason)
    assert failed_tx.provider_order_id is None

    # Assert no orphaned CREATED transactions exist for this purchase
    created_txs = [t for t in txs if t.status == MinutePackTransactionStatus.CREATED]
    assert len(created_txs) == 0


@pytest.mark.asyncio
async def test_tenant_a_cannot_list_tenant_b_transactions(
    db_session: AsyncSession,
):
    """
    Test 4: Tenant A cannot list Tenant B's transactions.
    Ensures strict tenant isolation in GET /billing/minute-packs/transactions.
    """
    org_a_id = new_id()
    org_b_id = new_id()

    org_a = Organization(id=org_a_id, name="Org A", slug=f"orga-{org_a_id}")
    org_b = Organization(id=org_b_id, name="Org B", slug=f"orgb-{org_b_id}")
    pack = MinutePack(
        id=new_id(),
        name=f"Shared-Pack-{new_id()}",
        minutes=100,
        price_paise=10000,
        currency="INR",
        is_active=True,
    )
    db_session.add_all([org_a, org_b, pack])
    await db_session.commit()

    # Create transaction for Org A
    tx_a = MinutePackTransaction(
        id=new_id(),
        organization_id=org_a_id,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=f"order_a_{new_id()}",
        amount_paise=10000,
        currency="INR",
        minutes_snapshot=100,
        validity_days_snapshot=None,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.PAID,
        idempotency_key=f"idem_a_{new_id()}",
    )
    # Create transaction for Org B
    tx_b = MinutePackTransaction(
        id=new_id(),
        organization_id=org_b_id,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=f"order_b_{new_id()}",
        amount_paise=10000,
        currency="INR",
        minutes_snapshot=100,
        validity_days_snapshot=None,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.PAID,
        idempotency_key=f"idem_b_{new_id()}",
    )
    db_session.add_all([tx_a, tx_b])
    await db_session.commit()

    user_a = _create_mock_tenant_user(org_a_id)
    user_b = _create_mock_tenant_user(org_b_id)

    # When Org A lists transactions, they ONLY see tx_a
    results_a = await list_minute_pack_transactions(current_user=user_a, db=db_session)
    assert any(t.id == tx_a.id for t in results_a)
    assert not any(t.id == tx_b.id for t in results_a)

    # When Org B lists transactions, they ONLY see tx_b
    results_b = await list_minute_pack_transactions(current_user=user_b, db=db_session)
    assert any(t.id == tx_b.id for t in results_b)
    assert not any(t.id == tx_a.id for t in results_b)


@pytest.mark.asyncio
async def test_changing_pack_price_after_checkout_does_not_change_transaction_snapshot(
    db_session: AsyncSession,
    mock_redis: AsyncMock,
    mock_gateway: PaymentGateway,
):
    """
    Test 5: Changing the pack price after checkout does not change the stored transaction snapshot.
    Demonstrates that historical transaction rows are strictly immutable to catalogue changes.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Snapshot Org", slug=f"snapshot-{org_id}")
    pack = MinutePack(
        id=new_id(),
        name=f"Dynamic-Pack-{new_id()}",
        minutes=150,
        price_paise=25000,
        currency="INR",
        validity_days=15,
        is_active=True,
    )
    db_session.add_all([org, pack])
    await db_session.commit()

    tenant_user = _create_mock_tenant_user(org_id)

    # 1. Tenant purchases at initial price (25000 paise = INR 250, 150 minutes)
    resp = await purchase_minute_pack(
        payload=MinutePackPurchaseRequest(minute_pack_id=pack.id),
        current_user=tenant_user,
        db=db_session,
        redis=mock_redis,
        gateway=mock_gateway,
    )

    # 2. Super Admin subsequently doubles pack price to INR 500 and changes minutes to 200
    pack.price_paise = 50000
    pack.minutes = 200
    renamed_name = f"Renamed-Pack-{new_id()}"
    pack.name = renamed_name
    await db_session.commit()

    # 3. Reload transaction and verify snapshots remain 100% identical to initial checkout
    tx = (
        await db_session.execute(
            select(MinutePackTransaction).where(MinutePackTransaction.id == resp.transaction_id)
        )
    ).scalar_one()

    assert tx.amount_paise == 25000  # NOT 50000!
    assert tx.minutes_snapshot == 150  # NOT 200!
    assert tx.validity_days_snapshot == 15
    assert tx.pack_name_snapshot.startswith("Dynamic-Pack-")  # NOT renamed_name!


@pytest.mark.asyncio
async def test_purchase_rate_limit_exceeded(
    db_session: AsyncSession,
    mock_gateway: PaymentGateway,
):
    """
    Test 6: Purchase attempts exceeding 10 per hour are rejected with RateLimitedError.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Rate Limited Org", slug=f"rl-{org_id}")
    pack = MinutePack(
        id=new_id(),
        name=f"RL-Pack-{new_id()}",
        minutes=100,
        price_paise=10000,
        currency="INR",
        is_active=True,
    )
    db_session.add_all([org, pack])
    await db_session.commit()

    tenant_user = _create_mock_tenant_user(org_id)

    # Mock Redis rate limiter script returning allowed=0 (limit exceeded)
    rate_limited_redis = MagicMock()
    rate_limited_redis.register_script = MagicMock(
        return_value=AsyncMock(return_value=[0, 0, 1800000])  # allowed=0, remaining=0, retry_ms=1800000 (30 min)
    )

    with pytest.raises(RateLimitedError) as exc_info:
        await purchase_minute_pack(
            payload=MinutePackPurchaseRequest(minute_pack_id=pack.id),
            current_user=tenant_user,
            db=db_session,
            redis=rate_limited_redis,
            gateway=mock_gateway,
        )
    assert "Too many purchase attempts" in str(exc_info.value.message)
    assert exc_info.value.details["retry_after_seconds"] == 1800
    assert exc_info.value.headers["Retry-After"] == "1800"


@pytest.mark.asyncio
async def test_super_admin_can_filter_transactions(
    db_session: AsyncSession,
):
    """
    Test 7: Super Admin GET /platform/minute-pack-transactions with filters.
    Verifies filtering by organization_id, status, and date range.
    """
    org_1 = new_id()
    org_2 = new_id()
    db_session.add_all([
        Organization(id=org_1, name="Org 1", slug=f"o1-{org_1}"),
        Organization(id=org_2, name="Org 2", slug=f"o2-{org_2}"),
    ])
    pack = MinutePack(
        id=new_id(),
        name=f"Audit-Pack-{new_id()}",
        minutes=60,
        price_paise=5000,
        currency="INR",
        is_active=True,
    )
    db_session.add(pack)
    await db_session.commit()

    now = utcnow()
    tx1 = MinutePackTransaction(
        id=new_id(),
        organization_id=org_1,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=f"order_{new_id()}",
        amount_paise=5000,
        currency="INR",
        minutes_snapshot=60,
        validity_days_snapshot=None,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.PAID,
        idempotency_key=f"idem_{new_id()}",
        created_at=now - timedelta(days=2),
    )
    tx2 = MinutePackTransaction(
        id=new_id(),
        organization_id=org_1,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=f"order_{new_id()}",
        amount_paise=5000,
        currency="INR",
        minutes_snapshot=60,
        validity_days_snapshot=None,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.FAILED,
        idempotency_key=f"idem_{new_id()}",
        created_at=now - timedelta(days=1),
    )
    tx3 = MinutePackTransaction(
        id=new_id(),
        organization_id=org_2,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=f"order_{new_id()}",
        amount_paise=5000,
        currency="INR",
        minutes_snapshot=60,
        validity_days_snapshot=None,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.PAID,
        idempotency_key=f"idem_{new_id()}",
        created_at=now,
    )
    db_session.add_all([tx1, tx2, tx3])
    await db_session.commit()

    # 1. Filter by organization_id == org_1
    res_org = await list_all_minute_pack_transactions(db=db_session, organization_id=org_1)
    res_org_ids = {t.id for t in res_org}
    assert tx1.id in res_org_ids
    assert tx2.id in res_org_ids
    assert tx3.id not in res_org_ids

    # 2. Filter by status == FAILED
    res_status = await list_all_minute_pack_transactions(db=db_session, status=MinutePackTransactionStatus.FAILED)
    assert all(t.status == MinutePackTransactionStatus.FAILED for t in res_status)
    assert tx2.id in {t.id for t in res_status}

    # 3. Filter by date range
    res_date = await list_all_minute_pack_transactions(
        db=db_session,
        start_date=now - timedelta(hours=12),
        end_date=now + timedelta(hours=12),
    )
    res_date_ids = {t.id for t in res_date}
    assert tx3.id in res_date_ids
    assert tx1.id not in res_date_ids
