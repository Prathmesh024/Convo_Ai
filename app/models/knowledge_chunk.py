"""``knowledge_chunks`` — ~400-word text chunks with 384-dim embeddings (pgvector).

Vector index: HNSW with cosine distance. The spec suggested IVFFlat, but an
IVFFlat index built by the initial migration is trained on an EMPTY table and
its centroids stay poor until manually rebuilt; HNSW needs no training data,
gives better recall/latency and is maintained incrementally on insert.
"""

from typing import TYPE_CHECKING, Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.config import EMBEDDING_DIMENSION
from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin
from app.models.types import EmbeddingVector

if TYPE_CHECKING:
    from app.models.knowledge_document import KnowledgeDocument


class KnowledgeChunk(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        # One chunk per position per document; leading column serves document lookups.
        Index("idx_kc_doc", "knowledge_document_id", "chunk_index", unique=True),
        Index(
            "idx_kc_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
        CheckConstraint("chunk_index >= 0", name="chunk_index_non_negative"),
    )

    knowledge_document_id: Mapped[str] = mapped_column(
        String(ID_LENGTH), ForeignKey("knowledge_documents.id", ondelete="CASCADE")
    )
    content: Mapped[str] = mapped_column(Text)
    # NOT NULL: a chunk without a vector is invisible to search. The ingestion
    # task writes chunks + embeddings + document status in ONE transaction.
    embedding: Mapped[list[float]] = mapped_column(EmbeddingVector(EMBEDDING_DIMENSION))
    chunk_index: Mapped[int] = mapped_column(Integer)
    metadata_: Mapped[dict[str, Any] | None] = mapped_column("metadata_", JSONB)  # {"page": 3, "section": "..."}

    document: Mapped["KnowledgeDocument"] = relationship(back_populates="chunks", lazy="raise")
