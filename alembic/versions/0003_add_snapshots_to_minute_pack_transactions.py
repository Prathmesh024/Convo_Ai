"""Add price, quota, and name snapshot columns to minute_pack_transactions.

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-26

# Reason: the grant must be built from what the customer was shown and charged,
# never from the live pack that an admin may have edited since.

* Adds minutes_snapshot (int, non-null)
* Adds validity_days_snapshot (int, nullable)
* Adds pack_name_snapshot (varchar(100), non-null)
* Relaxes provider_order_id to nullable=True so failed gateway orders can be recorded cleanly.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Add columns as nullable first
    op.add_column(
        "minute_pack_transactions",
        sa.Column("minutes_snapshot", sa.Integer(), nullable=True),
    )
    op.add_column(
        "minute_pack_transactions",
        sa.Column("validity_days_snapshot", sa.Integer(), nullable=True),
    )
    op.add_column(
        "minute_pack_transactions",
        sa.Column("pack_name_snapshot", sa.String(length=100), nullable=True),
    )

    # 2. Backfill snapshots from minute_packs for existing transactions (if any exist)
    op.execute(
        """
        UPDATE minute_pack_transactions
        SET minutes_snapshot = minute_packs.minutes,
            validity_days_snapshot = minute_packs.validity_days,
            pack_name_snapshot = minute_packs.name
        FROM minute_packs
        WHERE minute_pack_transactions.minute_pack_id = minute_packs.id
        """
    )
    # Default fallbacks if any orphan rows exist without matching minute_packs
    op.execute(
        """
        UPDATE minute_pack_transactions
        SET minutes_snapshot = 0
        WHERE minutes_snapshot IS NULL
        """
    )
    op.execute(
        """
        UPDATE minute_pack_transactions
        SET pack_name_snapshot = 'Unknown Pack'
        WHERE pack_name_snapshot IS NULL
        """
    )

    # 3. Alter required snapshot columns to NOT NULL
    op.alter_column("minute_pack_transactions", "minutes_snapshot", nullable=False)
    op.alter_column("minute_pack_transactions", "pack_name_snapshot", nullable=False)

    # 4. Make provider_order_id nullable so checkout failures can record FAILED status without an order_id
    op.alter_column("minute_pack_transactions", "provider_order_id", nullable=True)


def downgrade() -> None:
    op.alter_column("minute_pack_transactions", "provider_order_id", nullable=False)
    op.drop_column("minute_pack_transactions", "pack_name_snapshot")
    op.drop_column("minute_pack_transactions", "validity_days_snapshot")
    op.drop_column("minute_pack_transactions", "minutes_snapshot")
