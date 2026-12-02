"""``exotel_contacts`` — Exotel virtual-line (ExoPhone) mapping, circle routing, caller ID."""

from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, IdMixin, TimestampMixin, enum_type
from app.models.enums import CarrierStatus

if TYPE_CHECKING:
    from app.models.contact import Contact


class ExotelContact(IdMixin, TimestampMixin, Base):
    __tablename__ = "exotel_contacts"
    __table_args__ = (
        Index("idx_exotel_contacts_contact", "contact_id"),
        Index("idx_exotel_contacts_virtual_number", "virtual_number"),
    )

    contact_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("contacts.id", ondelete="CASCADE"))
    exotel_contact_sid: Mapped[str | None] = mapped_column(String(100))
    virtual_number: Mapped[str] = mapped_column(String(20))  # Assigned ExoPhone
    caller_id: Mapped[str | None] = mapped_column(String(20))
    call_flow_id: Mapped[str | None] = mapped_column(String(100))  # Exotel applet / passthru flow
    circle: Mapped[str | None] = mapped_column(String(50))  # Telecom circle: MH / DL / KA / TN
    carrier_status: Mapped[CarrierStatus] = mapped_column(
        enum_type(CarrierStatus, "carrier_status"),
        default=CarrierStatus.ACTIVE,
        server_default=CarrierStatus.ACTIVE.value,
    )
    metadata_: Mapped[dict[str, Any] | None] = mapped_column("metadata_", JSONB)

    contact: Mapped["Contact"] = relationship(back_populates="exotel_lines", lazy="raise")
