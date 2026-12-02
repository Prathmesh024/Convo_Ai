"""``minute_packs`` — add-on minute packages catalogue, managed by Super Admins only."""

from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, String, Text, text, true
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin

if TYPE_CHECKING:
    from app.models.platform_user import PlatformUser


class MinutePack(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    """
    Platform-level add-on minute pack catalogue.

    Configured by platform Super Admins. Not scoped to any single organization.
    """

    __tablename__ = "minute_packs"
    __table_args__ = (
        CheckConstraint("minutes > 0", name="minutes_positive"),
        CheckConstraint("price_paise >= 0", name="price_paise_non_negative"),
        CheckConstraint("validity_days IS NULL OR validity_days > 0", name="validity_days_positive"),
    )

    name: Mapped[str] = mapped_column(String(100), unique=True)
    description: Mapped[str | None] = mapped_column(Text)
    minutes: Mapped[int] = mapped_column(Integer)
    price_paise: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(String(3), default="INR", server_default=text("'INR'"))
    validity_days: Mapped[int | None] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    created_by_platform_user_id: Mapped[str | None] = mapped_column(
        String(ID_LENGTH), ForeignKey("platform_users.id", ondelete="SET NULL")
    )

    created_by: Mapped["PlatformUser | None"] = relationship(lazy="raise")
