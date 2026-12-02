"""
Celery tasks for Knowledge Base document processing, text extraction,
400-word sliding-window chunking, and OpenAI 384-d vector embedding (Section 7 & 12).

Queue: ``embeddings``
"""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.interfaces import EmbeddingProvider
from app.ai.registry import task_ai_registry
from app.celery_app import celery_app, run_async
from app.config import settings
from app.core.time import utcnow
from app.database import task_session
from app.models import KnowledgeBase, KnowledgeDocument
from app.models.enums import KnowledgeDocumentStatus, KnowledgeDocumentType
from app.services.knowledge_service import _extract_docx_text, _extract_pdf_text
from app.services.rag_service import ChunkInput, chunk_text, replace_document_chunks

logger = logging.getLogger(__name__)


def _download_s3_bytes(bucket: str, key: str) -> bytes:
    """Download raw file bytes from AWS S3 (imports boto3 lazily)."""
    import boto3  # type: ignore[import-not-found]

    client_kwargs: dict[str, Any] = {"region_name": settings.AWS_REGION}
    if settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY:
        client_kwargs["aws_access_key_id"] = settings.AWS_ACCESS_KEY_ID
        client_kwargs["aws_secret_access_key"] = settings.AWS_SECRET_ACCESS_KEY.get_secret_value()
    s3_client = boto3.client("s3", **client_kwargs)
    obj = s3_client.get_object(Bucket=bucket, Key=key)
    return bytes(obj["Body"].read())


def _extract_text_from_bytes(file_bytes: bytes, title_or_key: str) -> str:
    lower_name = title_or_key.lower()
    if lower_name.endswith(".pdf"):
        return _extract_pdf_text(file_bytes)
    if lower_name.endswith(".docx"):
        return _extract_docx_text(file_bytes)
    return file_bytes.decode("utf-8", errors="replace").strip()


def clean_html_text(html_content: str) -> str:
    """Remove scripts, styles, and HTML tags, returning plain clean text."""
    if not html_content:
        return ""
    text = re.sub(r"<(script|style)[^>]*>[\s\S]*?</\1>", " ", html_content, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


async def _resolve_document_text(doc: KnowledgeDocument) -> str:
    """Return ``doc.raw_content`` or fetch/extract it from S3 or ``source_url``."""
    if doc.raw_content and doc.raw_content.strip():
        return doc.raw_content.strip()

    if doc.type == KnowledgeDocumentType.URL:
        if not doc.source_url:
            raise ValueError(f"URL document {doc.id} has no source_url")
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(doc.source_url)
            resp.raise_for_status()
            return clean_html_text(resp.text)

    if doc.type == KnowledgeDocumentType.FILE:
        if doc.file_s3_key:
            file_bytes = _download_s3_bytes(settings.AWS_S3_BUCKET, doc.file_s3_key)
            return _extract_text_from_bytes(file_bytes, doc.file_s3_key or doc.title)
        if doc.file_url and doc.file_url.startswith(("http://", "https://")):
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                resp = await client.get(doc.file_url)
                resp.raise_for_status()
                return _extract_text_from_bytes(resp.content, doc.title)

    return ""


async def _async_process_document(
    document_id: str,
    db: AsyncSession | None = None,
    embeddings: EmbeddingProvider | None = None,
) -> dict[str, Any]:
    """Execute document chunking and vector embedding asynchronously."""
    if db is not None:
        return await _execute_process_document(document_id, db, embeddings)
    async with task_session() as session:
        return await _execute_process_document(document_id, session, embeddings)


async def _execute_process_document(
    document_id: str,
    db: AsyncSession,
    embeddings: EmbeddingProvider | None = None,
) -> dict[str, Any]:
    stmt = (
        select(KnowledgeDocument)
        .where(KnowledgeDocument.id == document_id)
        .options(selectinload(KnowledgeDocument.knowledge_base))
    )
    result = await db.execute(stmt)
    doc = result.scalar_one_or_none() if hasattr(result, "scalar_one_or_none") else None

    if doc is None:
        first_row = result.first() if hasattr(result, "first") else None
        if first_row is not None:
            doc = first_row[0] if isinstance(first_row, (tuple, list)) else first_row
            org_id = first_row[1] if isinstance(first_row, (tuple, list)) and len(first_row) > 1 else None
        else:
            return {"status": "not_found", "document_id": document_id}
    else:
        org_id = doc.knowledge_base.organization_id if getattr(doc, "knowledge_base", None) else None

    if doc.status == KnowledgeDocumentStatus.READY:
        return {"status": "ready", "document_id": document_id, "chunk_count": getattr(doc, "chunk_count", 0)}

    doc.status = KnowledgeDocumentStatus.PROCESSING
    doc.error_message = None
    doc.updated_at = utcnow()
    await db.commit()

    try:
        content = await _resolve_document_text(doc)
        if not content or not content.strip():
            raise ValueError("Document contains no extractable text")

        if not doc.raw_content:
            doc.raw_content = content
            await db.commit()

        text_chunks = chunk_text(
            content,
            chunk_words=settings.RAG_CHUNK_SIZE_WORDS,
            overlap_words=settings.RAG_CHUNK_OVERLAP_WORDS,
        )

        if embeddings is not None:
            vectors = await embeddings.embed(text_chunks) if text_chunks else []
        else:
            async with task_ai_registry() as ai:
                embed_fn = getattr(ai.embeddings, "embed_documents", None) or getattr(ai.embeddings, "embed")
                vectors = await embed_fn(text_chunks) if text_chunks else []

        chunk_inputs = [
            ChunkInput(
                content=chunk_str,
                embedding=vec,
                metadata={"chunk_index": idx, "title": doc.title, "document_id": doc.id},
            )
            for idx, (chunk_str, vec) in enumerate(zip(text_chunks, vectors, strict=True))
        ]

        stored_count = await replace_document_chunks(
            db=db,
            organization_id=org_id,
            document_id=doc.id,
            chunks=chunk_inputs,
        )
        chunk_count = stored_count if isinstance(stored_count, int) else len(text_chunks)
        doc.status = KnowledgeDocumentStatus.READY
        doc.chunk_count = chunk_count
        doc.error_message = None
        doc.updated_at = utcnow()
        await db.commit()

        return {
            "status": "ready",
            "document_id": doc.id,
            "chunk_count": chunk_count,
        }
    except Exception as exc:
        logger.error("Failed to process KnowledgeDocument %s: %s", document_id, exc, exc_info=True)
        doc.status = KnowledgeDocumentStatus.FAILED
        doc.error_message = str(exc)[:500]
        doc.updated_at = utcnow()
        await db.commit()
        raise


_process_document_async = _async_process_document


@celery_app.task(name="app.tasks.embedding_tasks.process_document", queue="embeddings")
def process_document(document_id: str) -> dict[str, Any]:
    """Celery task: extract text, chunk, embed with OpenAI 384d, and store in pgvector."""
    return run_async(_async_process_document(document_id))


@celery_app.task(name="app.tasks.embedding_tasks.generate_embeddings", queue="embeddings")
def generate_embeddings(texts: list[str]) -> list[list[float]]:
    """Celery task: generate 384-d embeddings for a batch of text strings."""

    async def _runner() -> list[list[float]]:
        if not texts:
            return []
        async with task_ai_registry() as ai:
            return await ai.embeddings.embed(texts)

    return run_async(_runner())
