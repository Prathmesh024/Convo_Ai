"""``usage_records`` — monthly usage rollups per org (synced hourly from Redis counters)."""

from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, Float, ForeignKey, Index, Integer, Numeric, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin

if TYPE_CHECKING:
    from app.models.organization import Organization


class UsageRecord(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "usage_records"
    __table_args__ = (
        Index("idx_usage_org_month", "organization_id", "period_month", unique=True),
        CheckConstraint(r"period_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'", name="period_month_format"),
    )

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    period_month: Mapped[str] = mapped_column(String(7))  # "2026-09"
    total_calls: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    total_minutes: Mapped[float] = mapped_column(Float, default=0.0, server_default=text("0"))
    groq_llm_tokens: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))
    groq_stt_seconds: Mapped[float] = mapped_column(Float, default=0.0, server_default=text("0"))
    groq_tts_chars: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))
    groq_cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0"), server_default=text("0"))
    tts_fallback_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))

    organization: Mapped["Organization"] = relationship(back_populates="usage_records", lazy="raise")
