"""``minute_pack_transactions`` — tenant-owned payment ledger for add-on minute pack purchases."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin, enum_type
from app.models.enums import MinutePackTransactionStatus

if TYPE_CHECKING:
    from app.models.minute_pack import MinutePack
    from app.models.organization import Organization


class MinutePackTransaction(IdMixin, CreatedAtMixin, Base):
    """
    Tenant-owned ledger of payments initiated and completed for add-on packs.

    Idempotent: the same Razorpay payment or idempotency key can never credit twice.
    """

    __tablename__ = "minute_pack_transactions"
    __table_args__ = (
        Index("idx_minute_pack_tx_org", "organization_id"),
        Index(
            "idx_minute_pack_tx_order_id",
            "provider_order_id",
            unique=True,
            postgresql_where=text("provider_order_id IS NOT NULL"),
        ),
        Index(
            "idx_minute_pack_tx_payment_id",
            "provider_payment_id",
            unique=True,
            postgresql_where=text("provider_payment_id IS NOT NULL"),
        ),
        Index("idx_minute_pack_tx_idempotency", "idempotency_key", unique=True),
        CheckConstraint("amount_paise >= 0", name="amount_paise_non_negative"),
    )

    # Scoped by organization_id (Hard rule: multi-tenant isolation)
    organization_id: Mapped[str] = mapped_column(
        String(ID_LENGTH), ForeignKey("organizations.id", ondelete="RESTRICT")
    )
    minute_pack_id: Mapped[str] = mapped_column(
        String(ID_LENGTH), ForeignKey("minute_packs.id", ondelete="RESTRICT")
    )
    provider: Mapped[str] = mapped_column(String(20), default="razorpay", server_default=text("'razorpay'"))
    provider_order_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    amount_paise: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="INR", server_default=text("'INR'"))

    # Snapshot fields: capture exactly what the tenant agreed to and paid for at purchase time.
    # The grant will be built from these snapshots, insulated from any future catalogue edits.
    minutes_snapshot: Mapped[int] = mapped_column(Integer)
    validity_days_snapshot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pack_name_snapshot: Mapped[str] = mapped_column(String(100))

    status: Mapped[MinutePackTransactionStatus] = mapped_column(
        enum_type(MinutePackTransactionStatus, "status", length=20),
        default=MinutePackTransactionStatus.CREATED,
        server_default=MinutePackTransactionStatus.CREATED.value,
    )
    idempotency_key: Mapped[str] = mapped_column(String(100))
    raw_webhook_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    failure_reason: Mapped[str | None] = mapped_column(Text)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))

    organization: Mapped["Organization"] = relationship(lazy="raise")
    minute_pack: Mapped["MinutePack"] = relationship(lazy="raise")
