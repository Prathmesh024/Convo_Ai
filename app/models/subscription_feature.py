"""``subscription_features`` — granular feature entitlements and quotas per subscription."""

from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, String, UniqueConstraint, text, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, IdMixin, TimestampMixin

if TYPE_CHECKING:
    from app.models.subscription import Subscription

UNLIMITED = -1


class SubscriptionFeature(IdMixin, TimestampMixin, Base):
    __tablename__ = "subscription_features"
    __table_args__ = (
        # One row per feature per subscription; its leading column serves subscription_id lookups.
        UniqueConstraint("subscription_id", "feature_key"),
        CheckConstraint("limit_value IS NULL OR limit_value >= -1", name="limit_value_valid"),
        CheckConstraint("used_value >= 0", name="used_value_non_negative"),
    )

    subscription_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("subscriptions.id", ondelete="CASCADE"))
    feature_key: Mapped[str] = mapped_column(String(100))  # custom_voices / api_access / webhooks
    feature_name: Mapped[str] = mapped_column(String(255))
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    limit_value: Mapped[int | None] = mapped_column(Integer)  # -1 = unlimited, NULL = not metered
    used_value: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    metadata_: Mapped[dict[str, Any] | None] = mapped_column("metadata_", JSONB)

    subscription: Mapped["Subscription"] = relationship(back_populates="features", lazy="raise")

    def has_quota(self, amount: int = 1) -> bool:
        if not self.is_enabled:
            return False
        if self.limit_value is None or self.limit_value == UNLIMITED:
            return True
        return self.used_value + amount <= self.limit_value
