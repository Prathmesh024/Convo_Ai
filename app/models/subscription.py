"""``subscriptions`` — each organization's subscription (1:1), with Super Admin metadata."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, IdMixin, TimestampMixin, enum_type
from app.models.enums import BillingCycle, PaymentGateway, SubscriptionStatus

if TYPE_CHECKING:
    from app.models.organization import Organization
    from app.models.plan import Plan
    from app.models.platform_user import PlatformUser
    from app.models.subscription_feature import SubscriptionFeature


class Subscription(IdMixin, TimestampMixin, Base):
    __tablename__ = "subscriptions"
    __table_args__ = (
        Index("idx_subscriptions_plan", "plan_id"),
        # Renewal / expiry sweeps: WHERE status = ? AND current_period_end < now
        Index("idx_subscriptions_status_period_end", "status", "current_period_end"),
        # Payment-gateway webhooks resolve the subscription by the gateway's ID.
        Index(
            "idx_subscriptions_gateway_sub",
            "gateway_subscription_id",
            unique=True,
            postgresql_where=text("gateway_subscription_id IS NOT NULL"),
        ),
        CheckConstraint("current_period_end > current_period_start", name="period_valid"),
    )

    organization_id: Mapped[str] = mapped_column(
        String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"), unique=True
    )
    plan_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("plans.id", ondelete="RESTRICT"))
    status: Mapped[SubscriptionStatus] = mapped_column(
        enum_type(SubscriptionStatus, "status"),
        default=SubscriptionStatus.TRIAL,
        server_default=SubscriptionStatus.TRIAL.value,
    )
    billing_cycle: Mapped[BillingCycle] = mapped_column(
        enum_type(BillingCycle, "billing_cycle"),
        default=BillingCycle.MONTHLY,
        server_default=BillingCycle.MONTHLY.value,
    )
    current_period_start: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    current_period_end: Mapped[datetime] = mapped_column(DateTime(timezone=False))
    payment_gateway: Mapped[PaymentGateway | None] = mapped_column(
        enum_type(PaymentGateway, "payment_gateway", length=50)
    )
    gateway_subscription_id: Mapped[str | None] = mapped_column(Text)
    admin_notes: Mapped[str | None] = mapped_column(Text)
    managed_by_admin_id: Mapped[str | None] = mapped_column(
        String(ID_LENGTH), ForeignKey("platform_users.id", ondelete="SET NULL")
    )
    metadata_: Mapped[dict[str, Any] | None] = mapped_column("metadata_", JSONB)

    organization: Mapped["Organization"] = relationship(back_populates="subscription", lazy="raise")
    plan: Mapped["Plan"] = relationship(lazy="raise")
    managed_by: Mapped["PlatformUser | None"] = relationship(lazy="raise")
    features: Mapped[list["SubscriptionFeature"]] = relationship(
        back_populates="subscription", lazy="raise", cascade="all, delete-orphan", passive_deletes=True
    )
