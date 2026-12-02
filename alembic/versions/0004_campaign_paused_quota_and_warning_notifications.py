"""Add PAUSED_QUOTA to CampaignStatus, pause_reason to campaigns, and create quota_warning_notifications table.

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-26

# Reason:
# 1. Campaigns must pause automatically when organization quota is depleted (PAUSED_QUOTA).
# 2. Add pause_reason to campaigns to record why it paused ('quota').
# 3. Create quota_warning_notifications to persist 80%, 90%, 100% threshold warning markers across Redis restarts.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # 1. Update check constraint on campaigns.status to include 'PAUSED_QUOTA'
    op.execute("ALTER TABLE campaigns DROP CONSTRAINT IF EXISTS ck_campaigns_status;")
    op.execute("ALTER TABLE campaigns DROP CONSTRAINT IF EXISTS status;")
    op.create_check_constraint(
        "ck_campaigns_status",
        "campaigns",
        "status IN ('DRAFT', 'SCHEDULED', 'RUNNING', 'PAUSED', 'PAUSED_QUOTA', 'COMPLETED', 'CANCELLED', 'FAILED')",
    )

    # 2. Add pause_reason column to campaigns
    op.add_column(
        "campaigns",
        sa.Column("pause_reason", sa.String(length=50), nullable=True),
    )

    # 3. Create quota_warning_notifications table
    op.create_table(
        "quota_warning_notifications",
        sa.Column("id", sa.String(length=26), nullable=False),
        sa.Column("organization_id", sa.String(length=26), nullable=False),
        sa.Column("cycle_id", sa.String(length=50), nullable=False),
        sa.Column("threshold_pct", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("(now() AT TIME ZONE 'utc')"), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "cycle_id", "threshold_pct", name="uq_quota_warning_org_cycle_pct"),
    )
    op.create_index(
        "idx_quota_warning_org_cycle",
        "quota_warning_notifications",
        ["organization_id", "cycle_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_quota_warning_org_cycle", table_name="quota_warning_notifications")
    op.drop_table("quota_warning_notifications")

    op.drop_column("campaigns", "pause_reason")

    op.execute("ALTER TABLE campaigns DROP CONSTRAINT IF EXISTS ck_campaigns_status;")
    op.create_check_constraint(
        "ck_campaigns_status",
        "campaigns",
        "status IN ('DRAFT', 'SCHEDULED', 'RUNNING', 'PAUSED', 'COMPLETED', 'CANCELLED', 'FAILED')",
    )
