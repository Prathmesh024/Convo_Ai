"""``api_keys`` — public REST API keys. Only a bcrypt hash is stored, never the key.

Lookup works by ``key_prefix`` (bcrypt hashes cannot be searched), then the
candidate rows are verified with bcrypt.
"""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, Text, text, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin

if TYPE_CHECKING:
    from app.models.organization import Organization


class ApiKey(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "api_keys"
    __table_args__ = (
        Index("idx_api_keys_org", "organization_id"),
        Index("idx_api_keys_prefix", "key_prefix", postgresql_where=text("is_active")),
    )

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(255))
    key_prefix: Mapped[str] = mapped_column(String(8))
    key_hash: Mapped[str] = mapped_column(Text)
    # Least-privilege scopes, same shape as roles.permissions: {"calls": ["read", "write"]}
    scopes: Mapped[dict[str, list[str]]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    organization: Mapped["Organization"] = relationship(back_populates="api_keys", lazy="raise")
