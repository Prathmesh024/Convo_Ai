"""``quota_warning_notifications`` — persistent audit log for 80%, 90%, 100% threshold notifications.

Stores markers permanently in PostgreSQL so a Redis wipe/flush never causes
re-delivery of duplicate warning emails/webhooks within the same billing cycle.
"""

from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin

if TYPE_CHECKING:
    from app.models.organization import Organization


class QuotaWarningNotification(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "quota_warning_notifications"
    __table_args__ = (
        UniqueConstraint("organization_id", "cycle_id", "threshold_pct", name="uq_quota_warning_org_cycle_pct"),
        Index("idx_quota_warning_org_cycle", "organization_id", "cycle_id"),
    )

    organization_id: Mapped[str] = mapped_column(
        String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    cycle_id: Mapped[str] = mapped_column(String(50), nullable=False)
    threshold_pct: Mapped[int] = mapped_column(Integer, nullable=False)

    organization: Mapped["Organization"] = relationship(lazy="raise")
