"""``minute_grants`` — tenant-owned minute balance entitlements (purchased, admin granted, or promo)."""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin, enum_type
from app.models.enums import MinuteGrantSource, MinuteGrantStatus

if TYPE_CHECKING:
    from app.models.minute_pack import MinutePack
    from app.models.minute_pack_transaction import MinutePackTransaction
    from app.models.organization import Organization


class MinuteGrant(IdMixin, CreatedAtMixin, Base):
    """
    Tenant-owned minute grant ledger representing actual usable seconds.

    An organization can have multiple active grants (e.g. from multiple pack purchases).
    When calls run, grants are consumed in FIFO order (soonest expiring first).
    """

    __tablename__ = "minute_grants"
    __table_args__ = (
        Index("idx_minute_grants_org_status_expires", "organization_id", "status", "expires_at"),
        CheckConstraint("seconds_granted > 0", name="seconds_granted_positive"),
        CheckConstraint("seconds_used >= 0 AND seconds_used <= seconds_granted", name="seconds_used_valid"),
    )

    organization_id: Mapped[str] = mapped_column(
        String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE")
    )
    source: Mapped[MinuteGrantSource] = mapped_column(
        enum_type(MinuteGrantSource, "source", length=20)
    )
    minute_pack_id: Mapped[str | None] = mapped_column(
        String(ID_LENGTH), ForeignKey("minute_packs.id", ondelete="SET NULL")
    )
    minute_pack_transaction_id: Mapped[str | None] = mapped_column(
        String(ID_LENGTH), ForeignKey("minute_pack_transactions.id", ondelete="SET NULL")
    )
    seconds_granted: Mapped[int] = mapped_column(Integer)
    seconds_used: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    status: Mapped[MinuteGrantStatus] = mapped_column(
        enum_type(MinuteGrantStatus, "status", length=20),
        default=MinuteGrantStatus.ACTIVE,
        server_default=MinuteGrantStatus.ACTIVE.value,
    )

    organization: Mapped["Organization"] = relationship(lazy="raise")
    minute_pack: Mapped["MinutePack | None"] = relationship(lazy="raise")
    transaction: Mapped["MinutePackTransaction | None"] = relationship(lazy="raise")
