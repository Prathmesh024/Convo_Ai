"""
``minute_ledger`` — append-only ledger for all minute balance adjustments and usage.

CRITICAL ARCHITECTURAL GUARANTEE:
This table is strictly append-only. Rows in this table are NEVER updated or deleted.
Every modification to an organization's minute quota or add-on balance is represented
as a new delta entry with the resulting balance_after_seconds snapshot.
"""

from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin, enum_type
from app.models.enums import MinuteLedgerEntryType

if TYPE_CHECKING:
    from app.models.call import Call
    from app.models.minute_grant import MinuteGrant
    from app.models.organization import Organization


class MinuteLedger(IdMixin, CreatedAtMixin, Base):
    """
    Append-only audit trail for minute consumption, grants, expirations, and adjustments.

    Never updated or deleted. Provides a complete, immutable financial-grade audit log.
    """

    __tablename__ = "minute_ledger"
    __table_args__ = (
        Index("idx_minute_ledger_org_created", "organization_id", "created_at"),
        Index("idx_minute_ledger_call_entry", "call_id", "entry_type"),
    )

    organization_id: Mapped[str] = mapped_column(
        String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE")
    )
    call_id: Mapped[str | None] = mapped_column(
        String(ID_LENGTH), ForeignKey("calls.id", ondelete="SET NULL")
    )
    minute_grant_id: Mapped[str | None] = mapped_column(
        String(ID_LENGTH), ForeignKey("minute_grants.id", ondelete="SET NULL")
    )
    entry_type: Mapped[MinuteLedgerEntryType] = mapped_column(
        enum_type(MinuteLedgerEntryType, "entry_type", length=20)
    )
    # seconds_delta is positive for grants/refunds, negative for usage/expiries.
    seconds_delta: Mapped[int] = mapped_column(Integer)
    # Total available seconds (plan remaining + unexpired addon balance) after this event.
    balance_after_seconds: Mapped[int] = mapped_column(Integer)

    organization: Mapped["Organization"] = relationship(lazy="raise")
    call: Mapped["Call | None"] = relationship(lazy="raise")
    minute_grant: Mapped["MinuteGrant | None"] = relationship(lazy="raise")
