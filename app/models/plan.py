"""``plans`` — subscription plan catalogue, managed by Super Admins only."""

from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, Integer, Numeric, String, text, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAtMixin, IdMixin


class Plan(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "plans"
    __table_args__ = (
        CheckConstraint("price_monthly >= 0 AND price_yearly >= 0", name="prices_non_negative"),
        CheckConstraint(
            "max_agents >= -1 AND max_calls_per_month >= -1 AND max_minutes_per_month >= -1 "
            "AND max_contacts >= -1 AND max_concurrent_calls >= 1 AND max_call_duration_sec >= 1",
            name="limits_valid",
        ),
    )

    name: Mapped[str] = mapped_column(String(100), unique=True)  # Starter / Growth / Business
    price_monthly: Mapped[Decimal] = mapped_column(Numeric(10, 2))  # INR
    price_yearly: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    # -1 = unlimited (except max_concurrent_calls and max_call_duration_sec, which are always hard caps).
    max_agents: Mapped[int] = mapped_column(Integer)
    max_calls_per_month: Mapped[int] = mapped_column(Integer)
    max_minutes_per_month: Mapped[int] = mapped_column(Integer)
    max_contacts: Mapped[int] = mapped_column(Integer)
    max_concurrent_calls: Mapped[int] = mapped_column(Integer)
    max_call_duration_sec: Mapped[int] = mapped_column(Integer, default=360, server_default=text("360"))
    # {"api_access": true, "webhooks": true, "custom_voices": {"enabled": false}, "knowledge_bases": 3}
    features: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

