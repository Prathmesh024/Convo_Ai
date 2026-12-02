"""``roles`` — RBAC roles. ``organization_id IS NULL`` marks a built-in system role."""

from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, ForeignKey, Index, String, false, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin

if TYPE_CHECKING:
    from app.models.organization import Organization
    from app.models.user import User

WILDCARD = "*"


class Role(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "roles"
    __table_args__ = (
        Index("idx_roles_org", "organization_id"),
        # Role names are unique per org, and system role names are globally unique.
        Index(
            "uq_roles_org_name",
            "organization_id",
            "name",
            unique=True,
            postgresql_where=text("organization_id IS NOT NULL"),
        ),
        Index("uq_roles_system_name", "name", unique=True, postgresql_where=text("organization_id IS NULL")),
    )

    organization_id: Mapped[str | None] = mapped_column(
        String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE")
    )
    name: Mapped[str] = mapped_column(String(100))
    # {"agents": ["read", "write", "delete"], "*": ["read"]}; "*" is a wildcard.
    permissions: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())

    organization: Mapped["Organization | None"] = relationship(back_populates="roles", lazy="raise")
    users: Mapped[list["User"]] = relationship(back_populates="role", lazy="raise")

    def has_permission(self, resource: str, action: str) -> bool:
        """True if this role grants ``action`` on ``resource`` (wildcards honoured)."""
        permissions = self.permissions or {}
        for key in (resource, WILDCARD):
            allowed = permissions.get(key) or []
            if action in allowed or WILDCARD in allowed:
                return True
        return False
