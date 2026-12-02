"""
Declarative base, naming conventions and shared column mixins.

* Deterministic constraint/index names (``naming_convention``) so Alembic
  migrations are stable and reviewable.
* IDs: ``VARCHAR(26)`` time-sortable ULIDs (``app.core.ids.new_id``).
* Timestamps: ``TIMESTAMP WITHOUT TIME ZONE`` in UTC (Section 11 / Rule 1),
  set by the app *and* defaulted by the DB for raw-SQL inserts.
* Relationships default to ``lazy="raise"``: under asyncio an implicit lazy
  load would fail at runtime, so every relationship must be eager-loaded
  explicitly (``selectinload`` / ``joinedload``). Mistakes surface in dev.
"""

from datetime import datetime
from enum import StrEnum
from typing import Final

from sqlalchemy import DateTime, Enum, MetaData, String, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.core.ids import ID_LENGTH, new_id
from app.core.time import utcnow

NAMING_CONVENTION: Final[dict[str, str]] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

UTC_NOW_SQL: Final = text("(now() AT TIME ZONE 'utc')")
E164_REGEX: Final[str] = r"^\+[1-9][0-9]{7,14}$"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def enum_type(enum_cls: type[StrEnum], name: str, length: int = 20) -> Enum:
    """VARCHAR(length) + CHECK (value IN (...)) storing the enum *values*."""
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=length,
        validate_strings=True,
        values_callable=lambda members: [member.value for member in members],
    )


def e164_check_sql(column: str) -> str:
    """SQL for a CHECK that a phone column is E.164 (Section 10.9); NULLs pass."""
    return f"{column} ~ '{E164_REGEX}'"


class IdMixin:
    id: Mapped[str] = mapped_column(String(ID_LENGTH), primary_key=True, default=new_id, sort_order=-100)


class CreatedAtMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), default=utcnow, server_default=UTC_NOW_SQL, sort_order=100
    )


class TimestampMixin(CreatedAtMixin):
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), default=utcnow, onupdate=utcnow, server_default=UTC_NOW_SQL, sort_order=101
    )


class SoftDeleteMixin:
    """Section 11 / Rule 10: rows are hidden, never removed. Filter ``deleted_at IS NULL``."""

    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), sort_order=99)

    @property
    def is_deleted(self) -> bool:
        return self.deleted_at is not None
