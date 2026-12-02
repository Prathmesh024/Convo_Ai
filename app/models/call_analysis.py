"""``call_analyses`` — post-call LLM analysis (summary, sentiment, disposition), one per call."""

from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin, enum_type
from app.models.enums import Sentiment

if TYPE_CHECKING:
    from app.models.call import Call


class CallAnalysis(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "call_analyses"

    call_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("calls.id", ondelete="CASCADE"), unique=True)
    summary: Mapped[str | None] = mapped_column(Text)
    sentiment: Mapped[Sentiment | None] = mapped_column(enum_type(Sentiment, "sentiment"))
    disposition: Mapped[str | None] = mapped_column(String(255))
    extracted_data: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    next_action: Mapped[str | None] = mapped_column(Text)
    groq_model_used: Mapped[str | None] = mapped_column(String(100))

    call: Mapped["Call"] = relationship(back_populates="analysis", lazy="raise")
