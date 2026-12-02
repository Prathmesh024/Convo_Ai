"""
RAG over pgvector — tenant-isolated retrieval and atomic chunk storage.

Tenant isolation: every similarity query joins the full chain
``agents → agent_knowledge_bases → knowledge_bases → knowledge_documents →
knowledge_chunks`` and filters ``knowledge_bases.organization_id`` AND
``agents.organization_id`` on the caller's tenant, so a forged agent ID from
another org returns nothing.

pgvector parameters: ``CAST(:query_vec AS vector)`` (Section 11 / Rule 2),
with the embedding passed as a *list* because the binary codec is registered
(Rule 6). ``str(embedding)`` would be rejected.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.interfaces import EmbeddingProvider
from app.config import EMBEDDING_DIMENSION, settings
from app.core.exceptions import NotFoundError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
from app.models.enums import KnowledgeDocumentStatus

_SEARCH_SQL = text(
    """
    SELECT kc.id            AS chunk_id,
           kd.id            AS document_id,
           kd.title         AS document_title,
           kc.content       AS content,
           kc.metadata_     AS metadata,
           kc.embedding <=> CAST(:query_vec AS vector) AS distance
    FROM knowledge_chunks kc
    JOIN knowledge_documents kd  ON kd.id = kc.knowledge_document_id
    JOIN knowledge_bases kb      ON kb.id = kd.knowledge_base_id
    JOIN agent_knowledge_bases akb ON akb.knowledge_base_id = kb.id
    JOIN agents a                ON a.id = akb.agent_id
    WHERE akb.agent_id = :agent_id
      AND a.organization_id = :organization_id
      AND a.deleted_at IS NULL
      AND kb.organization_id = :organization_id
      AND kd.status = 'READY'
    ORDER BY kc.embedding <=> CAST(:query_vec AS vector)
    LIMIT :top_k
    """
)


@dataclass(frozen=True, slots=True)
class RetrievedChunk:
    chunk_id: str
    document_id: str
    document_title: str
    content: str
    distance: float
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ChunkInput:
    content: str
    embedding: list[float]
    metadata: dict[str, Any] | None = field(default=None)


def chunk_text(
    content: str,
    *,
    chunk_words: int = settings.RAG_CHUNK_SIZE_WORDS,
    overlap_words: int = settings.RAG_CHUNK_OVERLAP_WORDS,
) -> list[str]:
    """Split text into ~``chunk_words``-word windows overlapping by ``overlap_words`` (Section 12)."""
    if overlap_words >= chunk_words:
        raise ValueError("overlap_words must be smaller than chunk_words")
    words = re.sub(r"\s+", " ", content).strip().split(" ")
    if not words or words == [""]:
        return []
    step = chunk_words - overlap_words
    chunks: list[str] = []
    for start in range(0, len(words), step):
        window = words[start : start + chunk_words]
        chunks.append(" ".join(window))
        if start + chunk_words >= len(words):
            break
    return chunks


def _check_dimension(vector: Sequence[float]) -> None:
    if len(vector) != EMBEDDING_DIMENSION:
        raise ValueError(f"Embedding has {len(vector)} dimensions; expected {EMBEDDING_DIMENSION}")


async def search_agent_knowledge(
    db: AsyncSession,
    *,
    organization_id: str,
    agent_id: str,
    query_embedding: Sequence[float],
    top_k: int = settings.RAG_TOP_K,
) -> list[RetrievedChunk]:
    """Top-k chunks from the agent's knowledge bases, nearest first (cosine distance)."""
    _check_dimension(query_embedding)
    result = await db.execute(
        _SEARCH_SQL,
        {
            "query_vec": list(query_embedding),
            "agent_id": agent_id,
            "organization_id": organization_id,
            "top_k": top_k,
        },
    )
    return [
        RetrievedChunk(
            chunk_id=row.chunk_id,
            document_id=row.document_id,
            document_title=row.document_title,
            content=row.content,
            distance=float(row.distance),
            metadata=row.metadata,
        )
        for row in result
    ]


async def retrieve_context(
    db: AsyncSession,
    embeddings: EmbeddingProvider,
    *,
    organization_id: str,
    agent_id: str,
    query: str,
    top_k: int = settings.RAG_TOP_K,
) -> list[RetrievedChunk]:
    """Embed the caller's utterance and return the most relevant chunks."""
    query_embedding = await embeddings.embed_query(query)
    return await search_agent_knowledge(
        db, organization_id=organization_id, agent_id=agent_id, query_embedding=query_embedding, top_k=top_k
    )


async def replace_document_chunks(
    db: AsyncSession,
    *,
    organization_id: str,
    document_id: str,
    chunks: Sequence[ChunkInput],
) -> int:
    """Atomically replace a document's chunks and mark it READY — one COMMIT.

    If anything fails, the transaction rolls back: no orphaned vectors and the
    document never shows READY with partial data.
    """
    for chunk in chunks:
        _check_dimension(chunk.embedding)
    owned = await db.execute(
        select(KnowledgeDocument.id)
        .join(KnowledgeBase, KnowledgeBase.id == KnowledgeDocument.knowledge_base_id)
        .where(KnowledgeDocument.id == document_id, KnowledgeBase.organization_id == organization_id)
        .with_for_update(of=KnowledgeDocument)
    )
    if owned.scalar_one_or_none() is None:
        raise NotFoundError("Knowledge document not found")
    try:
        await db.execute(delete(KnowledgeChunk).where(KnowledgeChunk.knowledge_document_id == document_id))
        if chunks:
            now = utcnow()
            await db.execute(
                insert(KnowledgeChunk),
                [
                    {
                        "id": new_id(),
                        "knowledge_document_id": document_id,
                        "content": chunk.content,
                        "embedding": chunk.embedding,
                        "chunk_index": index,
                        "metadata_": chunk.metadata,
                        "created_at": now,
                    }
                    for index, chunk in enumerate(chunks)
                ],
            )
        await db.execute(
            update(KnowledgeDocument)
            .where(KnowledgeDocument.id == document_id)
            .values(
                status=KnowledgeDocumentStatus.READY,
                chunk_count=len(chunks),
                error_message=None,
                updated_at=utcnow(),
            )
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    return len(chunks)
