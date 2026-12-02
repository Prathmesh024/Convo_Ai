"""``phone_numbers`` — E.164 numbers owned by an org, optionally bound to an agent."""

from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, String, true
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin, e164_check_sql, enum_type
from app.models.enums import PhoneNumberDirection, TelephonyProviderName

if TYPE_CHECKING:
    from app.models.agent import Agent
    from app.models.organization import Organization


class PhoneNumber(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "phone_numbers"
    __table_args__ = (
        Index("idx_phone_numbers_org", "organization_id"),
        Index("idx_phone_numbers_agent", "agent_id"),
        CheckConstraint(e164_check_sql("number"), name="number_e164"),
    )

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    number: Mapped[str] = mapped_column(String(20), unique=True)
    provider: Mapped[str] = mapped_column(String(50), default="exotel", server_default="exotel")
    provider_sid: Mapped[str | None] = mapped_column(String(100))
    agent_id: Mapped[str | None] = mapped_column(String(ID_LENGTH), ForeignKey("agents.id", ondelete="SET NULL"))
    direction: Mapped[PhoneNumberDirection] = mapped_column(
        enum_type(PhoneNumberDirection, "direction"),
        default=PhoneNumberDirection.BOTH,
        server_default=PhoneNumberDirection.BOTH.value,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    organization: Mapped["Organization"] = relationship(back_populates="phone_numbers", lazy="raise")
    agent: Mapped["Agent | None"] = relationship(back_populates="phone_numbers", lazy="raise")
