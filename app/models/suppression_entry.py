"""``suppression_entries`` — per-org Do-Not-Call list, checked before EVERY dispatch."""

from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin, e164_check_sql

if TYPE_CHECKING:
    from app.models.organization import Organization


class SuppressionEntry(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "suppression_entries"
    __table_args__ = (
        # Also serves the pre-dial lookup: WHERE organization_id = :org AND phone_number = :to
        Index("idx_suppression_org_phone", "organization_id", "phone_number", unique=True),
        CheckConstraint(e164_check_sql("phone_number"), name="phone_number_e164"),
    )

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    phone_number: Mapped[str] = mapped_column(String(20))
    reason: Mapped[str | None] = mapped_column(Text)

    organization: Mapped["Organization"] = relationship(back_populates="suppression_entries", lazy="raise")
