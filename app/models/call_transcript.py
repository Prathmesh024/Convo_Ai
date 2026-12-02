"""``call_transcripts`` — full turn-by-turn transcript, exactly one per call."""

from typing import TYPE_CHECKING, Any

from sqlalchemy import ForeignKey, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin

if TYPE_CHECKING:
    from app.models.call import Call


class CallTranscript(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "call_transcripts"

    call_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("calls.id", ondelete="CASCADE"), unique=True)
    raw_transcript: Mapped[str | None] = mapped_column(Text)
    # [{"speaker": "agent" | "caller", "text": "...", "ts": 1.2}, ...]
    turns: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default=text("'[]'::jsonb"))

    call: Mapped["Call"] = relationship(back_populates="transcript", lazy="raise")
