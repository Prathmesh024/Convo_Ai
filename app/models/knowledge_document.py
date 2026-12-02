"""``knowledge_documents`` — uploaded source content (PDF/DOCX/text/URL) and its processing state."""

from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, IdMixin, TimestampMixin, enum_type
from app.models.enums import KnowledgeDocumentStatus, KnowledgeDocumentType

if TYPE_CHECKING:
    from app.models.knowledge_base import KnowledgeBase
    from app.models.knowledge_chunk import KnowledgeChunk


class KnowledgeDocument(IdMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_documents"
    __table_args__ = (
        # Serves both "documents of a KB" and the RAG filter status = 'READY'.
        Index("idx_kd_kb", "knowledge_base_id", "status"),
        CheckConstraint("type <> 'URL' OR source_url IS NOT NULL", name="url_requires_source"),
        CheckConstraint("chunk_count >= 0", name="chunk_count_non_negative"),
    )

    knowledge_base_id: Mapped[str] = mapped_column(
        String(ID_LENGTH), ForeignKey("knowledge_bases.id", ondelete="CASCADE")
    )
    type: Mapped[KnowledgeDocumentType] = mapped_column(enum_type(KnowledgeDocumentType, "type"))
    title: Mapped[str] = mapped_column(String(500))
    source_url: Mapped[str | None] = mapped_column(Text)
    file_url: Mapped[str | None] = mapped_column(Text)
    file_s3_key: Mapped[str | None] = mapped_column(Text)
    raw_content: Mapped[str | None] = mapped_column(Text)
    status: Mapped[KnowledgeDocumentStatus] = mapped_column(
        enum_type(KnowledgeDocumentStatus, "status"),
        default=KnowledgeDocumentStatus.PENDING,
        server_default=KnowledgeDocumentStatus.PENDING.value,
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))

    knowledge_base: Mapped["KnowledgeBase"] = relationship(back_populates="documents", lazy="raise")
    chunks: Mapped[list["KnowledgeChunk"]] = relationship(
        back_populates="document", lazy="raise", cascade="all, delete-orphan", passive_deletes=True
    )
