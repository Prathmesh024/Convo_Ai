"""``platform_users`` — Super Admin accounts. Separate table, separate JWT secret."""

from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, String, Text, true
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAtMixin, IdMixin, enum_type
from app.models.enums import PlatformRole


class PlatformUser(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "platform_users"
    __table_args__ = (CheckConstraint("email = lower(email)", name="email_lowercase"),)

    email: Mapped[str] = mapped_column(String(320), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    full_name: Mapped[str] = mapped_column(String(255))
    platform_role: Mapped[PlatformRole] = mapped_column(
        enum_type(PlatformRole, "platform_role", length=50),
        default=PlatformRole.SUPER_ADMIN,
        server_default=PlatformRole.SUPER_ADMIN.value,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False))
