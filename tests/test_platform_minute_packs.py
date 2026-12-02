"""
Tests for Step 5: Add-On Minute Packs Super Admin Catalogue & Tenant Listing.

What this file does / Why it lives here:
Validates Super Admin CRUD operations for add-on minute packages, Pydantic field
validation constraints, platform audit log records, tenant-safe catalogue filtering,
the price snapshot immutability rule, and multi-tenant global catalogue visibility.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import AsyncIterator
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError
from starlette.requests import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import require_super_admin
from app.api.platform.minute_packs import (
    create_minute_pack,
    delete_minute_pack,
    get_minute_pack,
    list_minute_packs as admin_list_minute_packs,
    update_minute_pack,
)
from app.api.v1.billing import list_minute_packs as tenant_list_minute_packs
from app.config import settings
from app.core.exceptions import ConflictError, NotFoundError, PermissionDeniedError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models.enums import (
    MinuteGrantSource,
    MinuteGrantStatus,
    MinutePackTransactionStatus,
    PlatformRole,
)
from app.models.minute_grant import MinuteGrant
from app.models.minute_pack import MinutePack
from app.models.minute_pack_transaction import MinutePackTransaction
from app.models.organization import Organization
from app.models.platform_audit_log import PlatformAuditLog
from app.models.platform_user import PlatformUser
from app.schemas.minute_pack import (
    MinutePackCreate,
    MinutePackUpdate,
    TenantMinutePackResponse,
)
from app.services.auto_topup_service import AutoTopUpService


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
async def super_admin(db_session: AsyncSession) -> PlatformUser:
    admin_id = new_id()
    admin = PlatformUser(
        id=admin_id,
        email=f"admin_{admin_id.lower()}@vocai.ai",
        password_hash="fake_hash",
        full_name="Super Admin",
        platform_role=PlatformRole.SUPER_ADMIN,
        is_active=True,
    )
    db_session.add(admin)
    await db_session.commit()
    return admin


@pytest.fixture
def non_admin_user() -> PlatformUser:
    user = MagicMock(spec=PlatformUser)
    user.id = new_id()
    user.email = "manager@vocai.ai"
    user.platform_role = PlatformRole.PLATFORM_MANAGER
    user.is_active = True
    return user


@pytest.fixture
def mock_request() -> Request:
    req = MagicMock(spec=Request)
    req.client = MagicMock(host="127.0.0.1")
    return req


# ── 1. Authorization Guard Tests ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_non_admin_and_tenant_users_forbidden_on_platform_routes(
    super_admin: PlatformUser,
    non_admin_user: PlatformUser,
):
    """
    Test 1: Non-admin and tenant users get 403 on every /platform route.
    Confirms require_super_admin rejects non-super-admins with PermissionDeniedError.
    """
    # 1. Super Admin succeeds
    result = await require_super_admin(super_admin)
    assert result == super_admin

    # 2. Support / Non-admin fails with 403
    with pytest.raises(PermissionDeniedError, match="Super Admin role required"):
        await require_super_admin(non_admin_user)


# ── 2. Pydantic Validation Constraints ───────────────────────────────────────

def test_minute_pack_validation_valid():
    """Valid pack creation payload passes."""
    pack = MinutePackCreate(
        name="500 Minutes Booster",
        description="Great for seasonal traffic",
        minutes=500,
        price_paise=99900,
        currency="INR",
        validity_days=30,
        is_active=True,
        sort_order=1,
    )
    assert pack.name == "500 Minutes Booster"
    assert pack.minutes == 500
    assert pack.price_paise == 99900
    assert pack.currency == "INR"
    assert pack.validity_days == 30


def test_minute_pack_validation_errors_for_each_bad_field():
    """
    Test 2: Validation errors for each bad field:
      - minutes 1..100000
      - price_paise >= 0
      - validity_days 1..365 or null
      - name 1..80 chars
      - currency INR only
    """
    # 1. minutes <= 0
    with pytest.raises(ValidationError):
        MinutePackCreate(name="Bad Pack", minutes=0, price_paise=1000)

    # 2. minutes > 100000
    with pytest.raises(ValidationError):
        MinutePackCreate(name="Bad Pack", minutes=100001, price_paise=1000)

    # 3. price_paise < 0
    with pytest.raises(ValidationError):
        MinutePackCreate(name="Bad Pack", minutes=100, price_paise=-1)

    # 4. validity_days < 1
    with pytest.raises(ValidationError):
        MinutePackCreate(name="Bad Pack", minutes=100, price_paise=1000, validity_days=0)

    # 5. validity_days > 365
    with pytest.raises(ValidationError):
        MinutePackCreate(name="Bad Pack", minutes=100, price_paise=1000, validity_days=366)

    # 6. name empty (< 1 char)
    with pytest.raises(ValidationError):
        MinutePackCreate(name="", minutes=100, price_paise=1000)

    # 7. name > 80 chars
    with pytest.raises(ValidationError):
        MinutePackCreate(name="A" * 81, minutes=100, price_paise=1000)

    # 8. currency not allowed (USD rejected, INR only)
    with pytest.raises(ValidationError, match="not supported"):
        MinutePackCreate(name="Bad Currency", minutes=100, price_paise=1000, currency="USD")


# ── 3. Platform Audit Log Verification ───────────────────────────────────────

@pytest.mark.asyncio
async def test_audit_row_written_for_create_update_and_delete(
    db_session: AsyncSession,
    super_admin: PlatformUser,
    mock_request: Request,
):
    """
    Test 3: Every create/update/delete writes a platform_audit_logs row
    with the admin id, action, and before/after values.
    """
    unique_name = f"AuditPack-{new_id()[:8]}"

    # 1. CREATE
    create_payload = MinutePackCreate(
        name=unique_name,
        minutes=300,
        price_paise=69900,
        currency="INR",
        validity_days=60,
    )
    created = await create_minute_pack(
        payload=create_payload,
        request=mock_request,
        db=db_session,
        admin=super_admin,
    )
    assert created.id is not None

    # Verify create audit row
    audit_create = (
        await db_session.execute(
            select(PlatformAuditLog).where(
                PlatformAuditLog.action == "minute_pack.create",
                PlatformAuditLog.platform_user_id == super_admin.id,
            ).order_by(PlatformAuditLog.created_at.desc())
        )
    ).scalar_one_or_none()
    assert audit_create is not None
    assert audit_create.details["minute_pack_id"] == created.id
    assert audit_create.details["name"] == unique_name
    assert audit_create.details["minutes"] == 300

    # 2. UPDATE
    update_payload = MinutePackUpdate(
        price_paise=79900,
        validity_days=45,
    )
    updated = await update_minute_pack(
        id=created.id,
        payload=update_payload,
        request=mock_request,
        db=db_session,
        admin=super_admin,
    )
    assert updated.price_paise == 79900

    # Verify update audit row with before/after changes
    audit_update = (
        await db_session.execute(
            select(PlatformAuditLog).where(
                PlatformAuditLog.action == "minute_pack.update",
                PlatformAuditLog.platform_user_id == super_admin.id,
            ).order_by(PlatformAuditLog.created_at.desc())
        )
    ).scalar_one_or_none()
    assert audit_update is not None
    assert audit_update.details["minute_pack_id"] == created.id
    assert audit_update.details["changes"]["price_paise"]["old"] == 69900
    assert audit_update.details["changes"]["price_paise"]["new"] == 79900
    assert audit_update.details["changes"]["validity_days"]["old"] == 60
    assert audit_update.details["changes"]["validity_days"]["new"] == 45

    # 3. DELETE (Soft delete)
    del_res = await delete_minute_pack(
        id=created.id,
        request=mock_request,
        db=db_session,
        admin=super_admin,
    )
    assert del_res["id"] == created.id

    # Verify delete audit row
    audit_delete = (
        await db_session.execute(
            select(PlatformAuditLog).where(
                PlatformAuditLog.action == "minute_pack.delete",
                PlatformAuditLog.platform_user_id == super_admin.id,
            ).order_by(PlatformAuditLog.created_at.desc())
        )
    ).scalar_one_or_none()
    assert audit_delete is not None
    assert audit_delete.details["minute_pack_id"] == created.id


# ── 4. Soft-Delete and Inactive Filtering ────────────────────────────────────

@pytest.mark.asyncio
async def test_soft_deleted_and_inactive_packs_filtered_for_tenants(
    db_session: AsyncSession,
    super_admin: PlatformUser,
    mock_request: Request,
):
    """
    Test 4: Soft-deleted and inactive packs are hidden from the tenant list
    but still readable in the admin list.
    """
    # 1. Create Active Pack
    p_active = MinutePack(
        id=new_id(),
        name=f"Active-{new_id()}",
        minutes=100,
        price_paise=20000,
        currency="INR",
        is_active=True,
        sort_order=-1000,
    )
    # 2. Create Inactive Pack
    p_inactive = MinutePack(
        id=new_id(),
        name=f"Inactive-{new_id()}",
        minutes=200,
        price_paise=30000,
        currency="INR",
        is_active=False,
        sort_order=-999,
    )
    # 3. Create Soft-deleted Pack
    p_deleted = MinutePack(
        id=new_id(),
        name=f"Deleted-{new_id()}",
        minutes=300,
        price_paise=40000,
        currency="INR",
        is_active=True,
        deleted_at=utcnow(),
        sort_order=-998,
    )
    db_session.add_all([p_active, p_inactive, p_deleted])
    await db_session.commit()

    # Tenant list query: only active, non-deleted packs
    tenant_packs = await tenant_list_minute_packs(db=db_session)
    tenant_pack_ids = [p.id for p in tenant_packs]

    assert p_active.id in tenant_pack_ids
    assert p_inactive.id not in tenant_pack_ids
    assert p_deleted.id not in tenant_pack_ids

    # Verify tenant response fields strictly match TenantMinutePackResponse
    for tp in tenant_packs:
        assert hasattr(tp, "id")
        assert hasattr(tp, "name")
        assert hasattr(tp, "description")
        assert hasattr(tp, "minutes")
        assert hasattr(tp, "price_paise")
        assert hasattr(tp, "currency")
        assert hasattr(tp, "validity_days")
        assert not hasattr(tp, "created_by_platform_user_id")
        assert not hasattr(tp, "deleted_at")

    # Admin list query without include_deleted: sees active and inactive, not deleted
    admin_packs_normal = await admin_list_minute_packs(db=db_session, include_deleted=False, page_size=100)
    admin_ids_normal = [p.id for p in admin_packs_normal]
    assert p_active.id in admin_ids_normal
    assert p_inactive.id in admin_ids_normal
    assert p_deleted.id not in admin_ids_normal

    # Admin list query with include_deleted=True: sees ALL packs
    admin_packs_all = await admin_list_minute_packs(db=db_session, include_deleted=True, page_size=100)
    admin_ids_all = [p.id for p in admin_packs_all]
    assert p_active.id in admin_ids_all
    assert p_inactive.id in admin_ids_all
    assert p_deleted.id in admin_ids_all


# ── 5. Price Snapshot Immutability Rule ──────────────────────────────────────

@pytest.mark.asyncio
async def test_price_change_does_not_mutate_existing_transaction_or_grant(
    db_session: AsyncSession,
    super_admin: PlatformUser,
    mock_request: Request,
):
    """
    Test 5: Price Snapshot Rule.
    Changing a pack's price or minutes must NOT change past transactions or existing grants.
    """
    org_id = new_id()
    org = Organization(id=org_id, name="Snapshot Org", slug=f"snap-{org_id}")
    db_session.add(org)

    # 1. Create pack with initial price (500 min, INR 999 = 99900 paise)
    pack = MinutePack(
        id=new_id(),
        name=f"Pack-{new_id()}",
        minutes=500,
        price_paise=99900,
        currency="INR",
        validity_days=30,
        is_active=True,
    )
    db_session.add(pack)
    await db_session.commit()

    # 2. Record historical purchase transaction at initial price
    tx = MinutePackTransaction(
        id=new_id(),
        organization_id=org_id,
        minute_pack_id=pack.id,
        provider="razorpay",
        provider_order_id=f"order_{new_id()[:8]}",
        amount_paise=99900,
        currency="INR",
        minutes_snapshot=pack.minutes,
        validity_days_snapshot=pack.validity_days,
        pack_name_snapshot=pack.name,
        status=MinutePackTransactionStatus.PAID,
        idempotency_key=f"idem_{new_id()[:8]}",
    )
    db_session.add(tx)

    # 3. Issue grant based on initial 500 minutes (500 * 60 = 30000 seconds)
    grant = MinuteGrant(
        id=new_id(),
        organization_id=org_id,
        source=MinuteGrantSource.ADDON_PURCHASE,
        minute_pack_id=pack.id,
        minute_pack_transaction_id=tx.id,
        seconds_granted=30000,
        seconds_used=0,
        status=MinuteGrantStatus.ACTIVE,
    )
    db_session.add(grant)
    await db_session.commit()

    # 4. Super Admin increases price to INR 1499 (149900 paise) and minutes to 600
    update_payload = MinutePackUpdate(
        price_paise=149900,
        minutes=600,
    )
    await update_minute_pack(
        id=pack.id,
        payload=update_payload,
        request=mock_request,
        db=db_session,
        admin=super_admin,
    )

    # 5. Verify pack is updated
    await db_session.refresh(pack)
    assert pack.price_paise == 149900
    assert pack.minutes == 600

    # 6. Verify historical transaction amount_paise and snapshots are UNCHANGED
    await db_session.refresh(tx)
    assert tx.amount_paise == 99900  # Still original 99900, not 149900!
    assert tx.minutes_snapshot == 500
    assert tx.pack_name_snapshot == pack.name

    # 7. Verify existing grant seconds_granted is UNCHANGED
    await db_session.refresh(grant)
    assert grant.seconds_granted == 30000  # Still original 30000, not 36000!


# ── 6. Multi-Tenant Global Catalogue Visibility ─────────────────────────────

@pytest.mark.asyncio
async def test_tenant_a_and_tenant_b_see_same_global_catalogue(
    db_session: AsyncSession,
):
    """
    Test 6: Tenant A and Tenant B both see the same catalogue (it is global),
    and only active packs.
    """
    # Create two different organizations
    org1 = Organization(id=new_id(), name="Tenant Alpha", slug=f"alpha-{new_id()}")
    org2 = Organization(id=new_id(), name="Tenant Beta", slug=f"beta-{new_id()}")
    db_session.add_all([org1, org2])

    pack_shared = MinutePack(
        id=new_id(),
        name=f"SharedPack-{new_id()}",
        minutes=150,
        price_paise=29900,
        currency="INR",
        is_active=True,
    )
    db_session.add(pack_shared)
    await db_session.commit()

    # Tenant A and Tenant B queries both execute the same global catalogue query
    list_for_tenant_a = await tenant_list_minute_packs(db=db_session)
    list_for_tenant_b = await tenant_list_minute_packs(db=db_session)

    ids_a = [p.id for p in list_for_tenant_a]
    ids_b = [p.id for p in list_for_tenant_b]

    assert pack_shared.id in ids_a
    assert pack_shared.id in ids_b
    assert ids_a == ids_b


# ── 7. AutoTopUpService Skeleton ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_auto_topup_service_skeleton():
    """Test 7: AutoTopUpService skeleton methods raise NotImplementedError."""
    service = AutoTopUpService()
    with pytest.raises(NotImplementedError, match="roadmap skeleton"):
        await service.check_and_trigger_auto_topup("org_123")

    with pytest.raises(NotImplementedError, match="roadmap skeleton"):
        await service.configure_auto_topup("org_123", enabled=True, threshold_minutes=50, minute_pack_id="pack_1")

    with pytest.raises(NotImplementedError, match="roadmap skeleton"):
        await service.charge_saved_payment_method("org_123", minute_pack_id="pack_1")

    with pytest.raises(NotImplementedError, match="roadmap skeleton"):
        await service.disable_auto_topup("org_123")
