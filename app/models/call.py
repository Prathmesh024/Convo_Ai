"""``calls`` — every call: inbound, outbound or campaign. The platform's highest-write table."""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, IdMixin, TimestampMixin, enum_type
from app.models.enums import CallDirection, CallStatus

if TYPE_CHECKING:
    from app.models.agent import Agent
    from app.models.call_analysis import CallAnalysis
    from app.models.call_transcript import CallTranscript
    from app.models.campaign import Campaign
    from app.models.contact import Contact
    from app.models.phone_number import PhoneNumber


class Call(IdMixin, TimestampMixin, Base):
    __tablename__ = "calls"
    __table_args__ = (
        Index("idx_calls_org_created", "organization_id", text("created_at DESC")),
        Index("idx_calls_org_status", "organization_id", "status"),
        Index("idx_calls_agent", "agent_id"),
        Index("idx_calls_campaign", "campaign_id"),
        Index("idx_calls_contact", "contact_id"),
        Index("idx_calls_phone_number", "phone_number_id"),
        # Provider status callbacks look calls up by SID on every state change.
        Index("idx_calls_telephony_sid", "telephony_call_sid", postgresql_where=text("telephony_call_sid IS NOT NULL")),
        CheckConstraint("duration_sec IS NULL OR duration_sec >= 0", name="duration_non_negative"),
        CheckConstraint("ended_at IS NULL OR started_at IS NULL OR ended_at >= started_at", name="ended_after_started"),
    )

    # Required parents are RESTRICT: call records are billing evidence and must not vanish.
    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="RESTRICT"))
    agent_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("agents.id", ondelete="RESTRICT"))
    contact_id: Mapped[str | None] = mapped_column(String(ID_LENGTH), ForeignKey("contacts.id", ondelete="SET NULL"))
    campaign_id: Mapped[str | None] = mapped_column(String(ID_LENGTH), ForeignKey("campaigns.id", ondelete="SET NULL"))
    phone_number_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("phone_numbers.id", ondelete="RESTRICT"))
    direction: Mapped[CallDirection] = mapped_column(enum_type(CallDirection, "direction"))
    status: Mapped[CallStatus] = mapped_column(
        enum_type(CallStatus, "status", length=30), default=CallStatus.QUEUED, server_default=CallStatus.QUEUED.value
    )
    from_number: Mapped[str] = mapped_column(String(20))
    to_number: Mapped[str] = mapped_column(String(20))
    telephony_call_sid: Mapped[str | None] = mapped_column(String(100))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    duration_sec: Mapped[int | None] = mapped_column(Integer)
    recording_url: Mapped[str | None] = mapped_column(Text)

    # AI usage metering (rolled up into usage_records)
    groq_llm_tokens: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    groq_stt_seconds: Mapped[float] = mapped_column(Float, default=0.0, server_default=text("0"))
    groq_tts_chars: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    # String value, e.g. from CallEndReason ("quota_exhausted", "completed", "caller_hung_up")
    end_reason: Mapped[str | None] = mapped_column(String(100))

    agent: Mapped["Agent"] = relationship(lazy="raise")
    contact: Mapped["Contact | None"] = relationship(lazy="raise")
    campaign: Mapped["Campaign | None"] = relationship(lazy="raise")
    phone_number: Mapped["PhoneNumber"] = relationship(lazy="raise")
    transcript: Mapped["CallTranscript | None"] = relationship(
        back_populates="call", lazy="raise", uselist=False, cascade="all, delete-orphan", passive_deletes=True
    )
    analysis: Mapped["CallAnalysis | None"] = relationship(
        back_populates="call", lazy="raise", uselist=False, cascade="all, delete-orphan", passive_deletes=True
    )
