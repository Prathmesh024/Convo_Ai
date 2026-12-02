"""``org_audit_logs`` — every write action by org users (compliance trail)."""

from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, Index, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin

if TYPE_CHECKING:
    from app.models.user import User


class OrgAuditLog(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "org_audit_logs"
    __table_args__ = (
        Index("idx_org_audit_logs_org", "organization_id", text("created_at DESC")),
        Index("idx_org_audit_logs_resource", "organization_id", "resource_type", "resource_id"),
        Index("idx_org_audit_logs_user", "user_id"),
    )

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    # SET NULL: removing a user must not erase (or be blocked by) their audit history.
    user_id: Mapped[str | None] = mapped_column(String(ID_LENGTH), ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(200))  # agent.create / campaign.start
    resource_type: Mapped[str] = mapped_column(String(100))
    resource_id: Mapped[str | None] = mapped_column(String(ID_LENGTH))
    changes: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    ip_address: Mapped[str | None] = mapped_column(String(45))

    user: Mapped["User | None"] = relationship(lazy="raise")
