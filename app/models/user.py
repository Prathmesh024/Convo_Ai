"""``users`` — organization (customer) users. Separate from ``platform_users``.

Org users authenticate with a one-time code sent by email (ZeptoMail), so
``password_hash`` is nullable; it is kept for future password/SSO options.
"""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, IdMixin, TimestampMixin, enum_type
from app.models.enums import UserStatus

if TYPE_CHECKING:
    from app.models.organization import Organization
    from app.models.role import Role


class User(IdMixin, TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        Index("idx_users_org", "organization_id"),
        Index("idx_users_role", "role_id"),
        CheckConstraint("email = lower(email)", name="email_lowercase"),
    )

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str | None] = mapped_column(Text)
    full_name: Mapped[str] = mapped_column(String(255))
    role_id: Mapped[str | None] = mapped_column(String(ID_LENGTH), ForeignKey("roles.id", ondelete="RESTRICT"))
    status: Mapped[UserStatus] = mapped_column(
        enum_type(UserStatus, "status"), default=UserStatus.ACTIVE, server_default=UserStatus.ACTIVE.value
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))

    organization: Mapped["Organization"] = relationship(back_populates="users", lazy="raise")
    role: Mapped["Role | None"] = relationship(back_populates="users", lazy="raise")
