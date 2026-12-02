"""Add minute quota limits, minute packs, transactions, grants, and ledger.

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-22

* Adds max_call_duration_sec to plans (default 360 seconds / 6 minutes).
* Creates minute_packs: Super Admin-managed catalogue for extra minute add-ons.
* Creates minute_pack_transactions: Tenant-owned payment ledger with idempotency keys.
* Creates minute_grants: Tenant-owned minute balance entitlements (purchased, admin granted, promo).
* Creates minute_ledger: Append-only audit trail for all minute transactions and call usage.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Update plans: add max_call_duration_sec and backfill existing plans
    op.add_column(
        "plans",
        sa.Column("max_call_duration_sec", sa.Integer(), server_default=sa.text("360"), nullable=False),
    )
    op.execute("UPDATE plans SET max_call_duration_sec = 360 WHERE max_call_duration_sec IS NULL")
    op.drop_constraint(op.f("ck_plans_limits_valid"), "plans", type_="check")
    op.create_check_constraint(
        op.f("ck_plans_limits_valid"),
        "plans",
        "max_agents >= -1 AND max_calls_per_month >= -1 AND max_minutes_per_month >= -1 "
        "AND max_contacts >= -1 AND max_concurrent_calls >= 1 AND max_call_duration_sec >= 1",
    )

    # 2. minute_packs: platform-level catalogue (Super Admin managed)
    op.create_table(
        "minute_packs",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("minutes", sa.Integer(), nullable=False),
        sa.Column("price_paise", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="INR", nullable=False),
        sa.Column("validity_days", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_by_platform_user_id", sa.String(length=26), nullable=True),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
        sa.CheckConstraint("minutes > 0", name=op.f("ck_minute_packs_minutes_positive")),
        sa.CheckConstraint("price_paise >= 0", name=op.f("ck_minute_packs_price_paise_non_negative")),
        sa.CheckConstraint("validity_days IS NULL OR validity_days > 0", name=op.f("ck_minute_packs_validity_days_positive")),
        sa.ForeignKeyConstraint(
            ["created_by_platform_user_id"],
            ["platform_users.id"],
            name=op.f("fk_minute_packs_created_by_platform_user_id_platform_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_minute_packs")),
        sa.UniqueConstraint("name", name=op.f("uq_minute_packs_name")),
    )

    # 3. minute_pack_transactions: tenant-owned payment ledger
    op.create_table(
        "minute_pack_transactions",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("organization_id", sa.String(length=26), nullable=False),
        sa.Column("minute_pack_id", sa.String(length=26), nullable=False),
        sa.Column("provider", sa.String(length=20), server_default="razorpay", nullable=False),
        sa.Column("provider_order_id", sa.String(length=100), nullable=False),
        sa.Column("provider_payment_id", sa.String(length=100), nullable=True),
        sa.Column("amount_paise", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=3), server_default="INR", nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "CREATED", "PAID", "FAILED", "REFUNDED",
                name="status",
                native_enum=False,
                create_constraint=True,
                length=20,
            ),
            server_default="CREATED",
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=100), nullable=False),
        sa.Column("raw_webhook_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("paid_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
        sa.CheckConstraint("amount_paise >= 0", name=op.f("ck_minute_pack_transactions_amount_paise_non_negative")),
        sa.ForeignKeyConstraint(
            ["minute_pack_id"],
            ["minute_packs.id"],
            name=op.f("fk_minute_pack_transactions_minute_pack_id_minute_packs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_minute_pack_transactions_organization_id_organizations"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_minute_pack_transactions")),
    )
    op.create_index("idx_minute_pack_tx_org", "minute_pack_transactions", ["organization_id"], unique=False)
    op.create_index("idx_minute_pack_tx_order_id", "minute_pack_transactions", ["provider_order_id"], unique=True)
    op.create_index(
        "idx_minute_pack_tx_payment_id",
        "minute_pack_transactions",
        ["provider_payment_id"],
        unique=True,
        postgresql_where=sa.text("provider_payment_id IS NOT NULL"),
    )
    op.create_index("idx_minute_pack_tx_idempotency", "minute_pack_transactions", ["idempotency_key"], unique=True)

    # 4. minute_grants: tenant-owned minute balance entitlements
    op.create_table(
        "minute_grants",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("organization_id", sa.String(length=26), nullable=False),
        sa.Column(
            "source",
            sa.Enum(
                "ADDON_PURCHASE", "ADMIN_GRANT", "PROMO",
                name="source",
                native_enum=False,
                create_constraint=True,
                length=20,
            ),
            nullable=False,
        ),
        sa.Column("minute_pack_id", sa.String(length=26), nullable=True),
        sa.Column("minute_pack_transaction_id", sa.String(length=26), nullable=True),
        sa.Column("seconds_granted", sa.Integer(), nullable=False),
        sa.Column("seconds_used", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column(
            "status",
            sa.Enum(
                "ACTIVE", "EXHAUSTED", "EXPIRED", "REVOKED",
                name="status",
                native_enum=False,
                create_constraint=True,
                length=20,
            ),
            server_default="ACTIVE",
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
        sa.CheckConstraint("seconds_granted > 0", name=op.f("ck_minute_grants_seconds_granted_positive")),
        sa.CheckConstraint("seconds_used >= 0 AND seconds_used <= seconds_granted", name=op.f("ck_minute_grants_seconds_used_valid")),
        sa.ForeignKeyConstraint(
            ["minute_pack_id"],
            ["minute_packs.id"],
            name=op.f("fk_minute_grants_minute_pack_id_minute_packs"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["minute_pack_transaction_id"],
            ["minute_pack_transactions.id"],
            name=op.f("fk_minute_grants_minute_pack_transaction_id_minute_pack_transactions"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_minute_grants_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_minute_grants")),
    )
    op.create_index(
        "idx_minute_grants_org_status_expires",
        "minute_grants",
        ["organization_id", "status", "expires_at"],
        unique=False,
    )

    # 5. minute_ledger: append-only ledger for minute transactions and usage
    op.create_table(
        "minute_ledger",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("organization_id", sa.String(length=26), nullable=False),
        sa.Column("call_id", sa.String(length=26), nullable=True),
        sa.Column("minute_grant_id", sa.String(length=26), nullable=True),
        sa.Column(
            "entry_type",
            sa.Enum(
                "PLAN_USAGE", "ADDON_USAGE", "GRANT", "EXPIRY", "ADJUSTMENT",
                name="entry_type",
                native_enum=False,
                create_constraint=True,
                length=20,
            ),
            nullable=False,
        ),
        sa.Column("seconds_delta", sa.Integer(), nullable=False),
        sa.Column("balance_after_seconds", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
        sa.ForeignKeyConstraint(
            ["call_id"],
            ["calls.id"],
            name=op.f("fk_minute_ledger_call_id_calls"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["minute_grant_id"],
            ["minute_grants.id"],
            name=op.f("fk_minute_ledger_minute_grant_id_minute_grants"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name=op.f("fk_minute_ledger_organization_id_organizations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_minute_ledger")),
    )
    op.create_index("idx_minute_ledger_org_created", "minute_ledger", ["organization_id", "created_at"], unique=False)


def downgrade() -> None:
    # 1. Drop minute_ledger
    op.drop_index("idx_minute_ledger_org_created", table_name="minute_ledger")
    op.drop_table("minute_ledger")

    # 2. Drop minute_grants
    op.drop_index("idx_minute_grants_org_status_expires", table_name="minute_grants")
    op.drop_table("minute_grants")

    # 3. Drop minute_pack_transactions
    op.drop_index("idx_minute_pack_tx_idempotency", table_name="minute_pack_transactions")
    op.drop_index(
        "idx_minute_pack_tx_payment_id",
        table_name="minute_pack_transactions",
        postgresql_where=sa.text("provider_payment_id IS NOT NULL"),
    )
    op.drop_index("idx_minute_pack_tx_order_id", table_name="minute_pack_transactions")
    op.drop_index("idx_minute_pack_tx_org", table_name="minute_pack_transactions")
    op.drop_table("minute_pack_transactions")

    # 4. Drop minute_packs
    op.drop_table("minute_packs")

    # 5. Revert check constraint on plans and drop max_call_duration_sec column
    op.drop_constraint(op.f("ck_plans_limits_valid"), "plans", type_="check")
    op.create_check_constraint(
        op.f("ck_plans_limits_valid"),
        "plans",
        "max_agents >= -1 AND max_calls_per_month >= -1 AND max_minutes_per_month >= -1 "
        "AND max_contacts >= -1 AND max_concurrent_calls >= 1",
    )
    op.drop_column("plans", "max_call_duration_sec")
