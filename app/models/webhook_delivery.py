"""``webhook_deliveries`` — delivery log with exponential backoff (1s→5s→30s→5m→30m)."""

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin, enum_type
from app.models.enums import WebhookDeliveryStatus

if TYPE_CHECKING:
    from app.models.webhook_endpoint import WebhookEndpoint


class WebhookDelivery(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        Index("idx_webhook_deliveries_endpoint", "webhook_endpoint_id"),
        # Retry scanner: only undelivered rows, ordered by when they are due.
        Index(
            "idx_webhook_deliveries_due",
            "next_retry_at",
            postgresql_where=text("status IN ('PENDING', 'RETRYING')"),
        ),
        CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
    )

    webhook_endpoint_id: Mapped[str] = mapped_column(
        String(ID_LENGTH), ForeignKey("webhook_endpoints.id", ondelete="CASCADE")
    )
    event_type: Mapped[str] = mapped_column(String(100))  # call.completed / call.failed
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[WebhookDeliveryStatus] = mapped_column(
        enum_type(WebhookDeliveryStatus, "status"),
        default=WebhookDeliveryStatus.PENDING,
        server_default=WebhookDeliveryStatus.PENDING.value,
    )
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    last_response_code: Mapped[int | None] = mapped_column(Integer)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))

    endpoint: Mapped["WebhookEndpoint"] = relationship(back_populates="deliveries", lazy="raise")
