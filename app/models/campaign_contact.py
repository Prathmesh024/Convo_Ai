"""``campaign_contacts`` — a contact's enrollment in a campaign plus its dialing state."""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, IdMixin, TimestampMixin, enum_type
from app.models.enums import CampaignContactStatus

if TYPE_CHECKING:
    from app.models.call import Call
    from app.models.campaign import Campaign
    from app.models.contact import Contact


class CampaignContact(IdMixin, TimestampMixin, Base):
    __tablename__ = "campaign_contacts"
    __table_args__ = (
        # A contact is enrolled once per campaign. Its leading campaign_id also
        # serves every "WHERE campaign_id = ?" lookup.
        UniqueConstraint("campaign_id", "contact_id"),
        # Dispatcher hot path: next due contacts of a campaign.
        # WHERE campaign_id = ? AND status = 'QUEUED' AND next_attempt_at <= now ORDER BY next_attempt_at
        Index("idx_campaign_contacts_status", "campaign_id", "status", "next_attempt_at"),
        Index("idx_campaign_contacts_contact", "contact_id"),
        Index("idx_campaign_contacts_call", "call_id", postgresql_where=text("call_id IS NOT NULL")),
        CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
    )

    campaign_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("campaigns.id", ondelete="CASCADE"))
    contact_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("contacts.id", ondelete="CASCADE"))
    status: Mapped[CampaignContactStatus] = mapped_column(
        enum_type(CampaignContactStatus, "status", length=30),
        default=CampaignContactStatus.QUEUED,
        server_default=CampaignContactStatus.QUEUED.value,
    )
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    call_id: Mapped[str | None] = mapped_column(String(ID_LENGTH), ForeignKey("calls.id", ondelete="SET NULL"))

    campaign: Mapped["Campaign"] = relationship(back_populates="contacts", lazy="raise")
    contact: Mapped["Contact"] = relationship(back_populates="campaign_enrollments", lazy="raise")
    call: Mapped["Call | None"] = relationship(lazy="raise")
