"""``campaigns`` — bulk outbound calling with schedule windows, concurrency and retries."""

from datetime import date, time
from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, Date, ForeignKey, Index, Integer, String, Text, Time, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, IdMixin, TimestampMixin, enum_type
from app.models.enums import CampaignStatus

if TYPE_CHECKING:
    from app.models.agent import Agent
    from app.models.campaign_contact import CampaignContact
    from app.models.organization import Organization
    from app.models.phone_number import PhoneNumber


class Campaign(IdMixin, TimestampMixin, Base):
    __tablename__ = "campaigns"
    __table_args__ = (
        Index("idx_campaigns_org", "organization_id"),
        Index("idx_campaigns_org_status", "organization_id", "status"),
        Index("idx_campaigns_agent", "agent_id"),
        Index("idx_campaigns_phone_number", "phone_number_id"),
        # The fair-share dispatcher scans only live campaigns across all tenants.
        Index("idx_campaigns_dispatchable", "status", postgresql_where=text("status IN ('SCHEDULED', 'RUNNING')")),
        CheckConstraint("max_concurrency > 0", name="max_concurrency_positive"),
        CheckConstraint("total_contacts >= 0 AND completed_contacts >= 0", name="counters_non_negative"),
        CheckConstraint(
            "(calling_window_start IS NULL) = (calling_window_end IS NULL)", name="calling_window_complete"
        ),
    )

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    agent_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("agents.id", ondelete="RESTRICT"))
    phone_number_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("phone_numbers.id", ondelete="RESTRICT"))
    status: Mapped[CampaignStatus] = mapped_column(
        enum_type(CampaignStatus, "status"), default=CampaignStatus.DRAFT, server_default=CampaignStatus.DRAFT.value
    )
    start_date: Mapped[date | None] = mapped_column(Date)
    start_time: Mapped[time | None] = mapped_column(Time)
    timezone: Mapped[str] = mapped_column(String(50), default="Asia/Kolkata", server_default="Asia/Kolkata")
    calling_days: Mapped[list[str]] = mapped_column(
        JSONB,
        default=lambda: ["mon", "tue", "wed", "thu", "fri"],
        server_default=text("""'["mon", "tue", "wed", "thu", "fri"]'::jsonb"""),
    )
    calling_window_start: Mapped[time | None] = mapped_column(Time)
    calling_window_end: Mapped[time | None] = mapped_column(Time)
    max_concurrency: Mapped[int] = mapped_column(Integer, default=5, server_default=text("5"))
    retry_config: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        default=lambda: {"max_retries": 2, "interval_min": 30},
        server_default=text("""'{"max_retries": 2, "interval_min": 30}'::jsonb"""),
    )
    total_contacts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    completed_contacts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    pause_reason: Mapped[str | None] = mapped_column(String(50), nullable=True)

    organization: Mapped["Organization"] = relationship(back_populates="campaigns", lazy="raise")
    agent: Mapped["Agent"] = relationship(lazy="raise")
    phone_number: Mapped["PhoneNumber"] = relationship(lazy="raise")
    contacts: Mapped[list["CampaignContact"]] = relationship(
        back_populates="campaign", lazy="raise", cascade="all, delete-orphan", passive_deletes=True
    )
