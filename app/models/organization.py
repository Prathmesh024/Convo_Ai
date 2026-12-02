"""``organizations`` — the root tenant. Every tenant-owned table links back here."""

from typing import TYPE_CHECKING

from sqlalchemy import Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, IdMixin, TimestampMixin, enum_type
from app.models.enums import OrganizationStatus

if TYPE_CHECKING:
    from app.models.agent import Agent
    from app.models.api_key import ApiKey
    from app.models.campaign import Campaign
    from app.models.contact import Contact
    from app.models.knowledge_base import KnowledgeBase
    from app.models.phone_number import PhoneNumber
    from app.models.role import Role
    from app.models.subscription import Subscription
    from app.models.suppression_entry import SuppressionEntry
    from app.models.usage_record import UsageRecord
    from app.models.user import User
    from app.models.webhook_endpoint import WebhookEndpoint


class Organization(IdMixin, TimestampMixin, Base):
    __tablename__ = "organizations"
    __table_args__ = (Index("idx_organizations_status", "status"),)

    name: Mapped[str] = mapped_column(String(255))
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    logo_url: Mapped[str | None] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(String(50), default="Asia/Kolkata", server_default="Asia/Kolkata")
    status: Mapped[OrganizationStatus] = mapped_column(
        enum_type(OrganizationStatus, "status"),
        default=OrganizationStatus.ACTIVE,
        server_default=OrganizationStatus.ACTIVE.value,
    )

    users: Mapped[list["User"]] = relationship(back_populates="organization", lazy="raise", passive_deletes=True)
    roles: Mapped[list["Role"]] = relationship(back_populates="organization", lazy="raise", passive_deletes=True)
    agents: Mapped[list["Agent"]] = relationship(back_populates="organization", lazy="raise", passive_deletes=True)
    phone_numbers: Mapped[list["PhoneNumber"]] = relationship(
        back_populates="organization", lazy="raise", passive_deletes=True
    )
    contacts: Mapped[list["Contact"]] = relationship(back_populates="organization", lazy="raise", passive_deletes=True)
    suppression_entries: Mapped[list["SuppressionEntry"]] = relationship(
        back_populates="organization", lazy="raise", passive_deletes=True
    )
    campaigns: Mapped[list["Campaign"]] = relationship(
        back_populates="organization", lazy="raise", passive_deletes=True
    )
    knowledge_bases: Mapped[list["KnowledgeBase"]] = relationship(
        back_populates="organization", lazy="raise", passive_deletes=True
    )
    api_keys: Mapped[list["ApiKey"]] = relationship(back_populates="organization", lazy="raise", passive_deletes=True)
    webhook_endpoints: Mapped[list["WebhookEndpoint"]] = relationship(
        back_populates="organization", lazy="raise", passive_deletes=True
    )
    usage_records: Mapped[list["UsageRecord"]] = relationship(
        back_populates="organization", lazy="raise", passive_deletes=True
    )
    subscription: Mapped["Subscription | None"] = relationship(
        back_populates="organization", lazy="raise", uselist=False, passive_deletes=True
    )

    @property
    def is_operational(self) -> bool:
        """Org users may sign in and use the API (TRIAL counts as operational)."""
        return self.status in (OrganizationStatus.ACTIVE, OrganizationStatus.TRIAL)
