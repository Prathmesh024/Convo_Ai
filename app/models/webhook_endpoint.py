"""``webhook_endpoints`` — customer HTTPS URLs receiving event notifications.

``secret_encrypted`` is the per-endpoint HMAC-SHA256 signing secret (Section
10.8), Fernet-encrypted because it must be read back to sign each delivery.
"""

from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, String, Text, text, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin

if TYPE_CHECKING:
    from app.models.organization import Organization
    from app.models.webhook_delivery import WebhookDelivery


class WebhookEndpoint(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "webhook_endpoints"
    __table_args__ = (
        Index("idx_webhook_endpoints_org", "organization_id"),
        CheckConstraint("url LIKE 'https://%'", name="url_https_only"),  # Section 10.10
    )

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    url: Mapped[str] = mapped_column(Text)
    events: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))
    secret_encrypted: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    organization: Mapped["Organization"] = relationship(back_populates="webhook_endpoints", lazy="raise")
    deliveries: Mapped[list["WebhookDelivery"]] = relationship(
        back_populates="endpoint", lazy="raise", cascade="all, delete-orphan", passive_deletes=True
    )
