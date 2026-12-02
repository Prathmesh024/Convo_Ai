"""``platform_audit_logs`` — Super Admin actions (platform-level changes).

``target_org_id`` intentionally has no FK: the log must outlive the organization.
"""

from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin

if TYPE_CHECKING:
    from app.models.platform_user import PlatformUser


class PlatformAuditLog(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "platform_audit_logs"
    __table_args__ = (
        Index("idx_platform_audit_logs_created", text("created_at DESC")),
        Index("idx_platform_audit_logs_target_org", "target_org_id"),
        Index("idx_platform_audit_logs_user", "platform_user_id"),
    )

    platform_user_id: Mapped[str] = mapped_column(
        String(ID_LENGTH), ForeignKey("platform_users.id", ondelete="RESTRICT")
    )
    action: Mapped[str] = mapped_column(String(200))  # org.suspend / plan.create
    target_org_id: Mapped[str | None] = mapped_column(String(ID_LENGTH))
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    ip_address: Mapped[str | None] = mapped_column(String(45))

    platform_user: Mapped["PlatformUser"] = relationship(lazy="raise")
