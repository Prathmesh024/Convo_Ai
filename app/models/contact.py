"""``contacts`` — leads/customers to call. Soft-deleted (Section 11 / Rule 10)."""

from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin, e164_check_sql, enum_type
from app.models.enums import ContactStatus

if TYPE_CHECKING:
    from app.models.campaign_contact import CampaignContact
    from app.models.exotel_contact import ExotelContact
    from app.models.organization import Organization


class Contact(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    __tablename__ = "contacts"
    __table_args__ = (
        # One live contact per number per org; soft-deleted rows don't block re-import.
        Index(
            "idx_contacts_org_phone",
            "organization_id",
            "phone_number",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index("idx_contacts_org", "organization_id"),
        # Tag segmentation: WHERE tags @> '["EMI Due"]'
        Index("idx_contacts_tags", "tags", postgresql_using="gin", postgresql_ops={"tags": "jsonb_path_ops"}),
        CheckConstraint(e164_check_sql("phone_number"), name="phone_number_e164"),
    )

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    name: Mapped[str | None] = mapped_column(String(255))
    phone_number: Mapped[str] = mapped_column(String(20))
    email: Mapped[str | None] = mapped_column(String(320))
    company: Mapped[str | None] = mapped_column(String(255))
    tags: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    custom_fields: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    source: Mapped[str | None] = mapped_column(String(100))  # csv_import / api / landing_page / exotel
    status: Mapped[ContactStatus] = mapped_column(
        enum_type(ContactStatus, "status"), default=ContactStatus.ACTIVE, server_default=ContactStatus.ACTIVE.value
    )

    organization: Mapped["Organization"] = relationship(back_populates="contacts", lazy="raise")
    exotel_lines: Mapped[list["ExotelContact"]] = relationship(
        back_populates="contact", lazy="raise", cascade="all, delete-orphan", passive_deletes=True
    )
    campaign_enrollments: Mapped[list["CampaignContact"]] = relationship(
        back_populates="contact", lazy="raise", passive_deletes=True
    )
