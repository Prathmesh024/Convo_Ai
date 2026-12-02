"""Service layer for Knowledge Base, S3 file uploads, and Document RAG ingestion."""

import io
import logging
import re
import xml.etree.ElementTree as ET
import zipfile

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.registry import ai_registry
from app.config import settings
from app.core.exceptions import AppError, NotFoundError
from app.core.ids import new_id
from app.core.time import utcnow
from app.models import KnowledgeBase, KnowledgeChunk, KnowledgeDocument
from app.models.enums import KnowledgeDocumentStatus, KnowledgeDocumentType
from app.schemas.knowledge import (
    DocumentCreateText,
    DocumentCreateUrl,
    DocumentResponse,
    KnowledgeBaseCreate,
    KnowledgeBaseResponse,
    KnowledgeBaseUpdate,
    KnowledgeSearchHit,
    KnowledgeSearchResponse,
)
from app.services.rag_service import ChunkInput, chunk_text, replace_document_chunks

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB


def _extract_pdf_text(file_bytes: bytes) -> str:
    """Extract text from PDF bytes using pdfplumber or pypdf if available."""
    try:
        import pdfplumber  # type: ignore[import-not-found]

        pages_text: list[str] = []
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            for page in pdf.pages:
                txt = page.extract_text()
                if txt:
                    pages_text.append(txt)
        return "\n\n".join(pages_text).strip()
    except ImportError:
        pass

    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        reader = PdfReader(io.BytesIO(file_bytes))
        return "\n\n".join((p.extract_text() or "") for p in reader.pages).strip()
    except ImportError:
        pass

    raise AppError(
        "PDF text extraction library (pdfplumber) is not installed in this environment",
        code="PDF_EXTRACTOR_UNAVAILABLE",
    )


def _extract_docx_text(file_bytes: bytes) -> str:
    """Extract text from DOCX bytes using python-docx or stdlib zipfile XML parser."""
    try:
        import docx  # type: ignore[import-not-found]

        doc = docx.Document(io.BytesIO(file_bytes))
        return "\n\n".join(p.text for p in doc.paragraphs if p.text.strip()).strip()
    except ImportError:
        pass

    # Standard-library DOCX XML fallback (word/document.xml inside ZIP)
    try:
        with zipfile.ZipFile(io.BytesIO(file_bytes)) as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        paragraphs: list[str] = []
        for elem in root.iter():
            if elem.tag.endswith("}p"):
                texts = [t.text for t in elem.iter() if t.tag.endswith("}t") and t.text]
                if texts:
                    paragraphs.append("".join(texts))
        return "\n\n".join(paragraphs).strip()
    except Exception as exc:
        raise AppError(f"Could not parse DOCX file: {exc}", code="INVALID_DOCX") from exc


class KnowledgeService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_knowledge_bases(self, organization_id: str) -> list[KnowledgeBaseResponse]:
        stmt = (
            select(
                KnowledgeBase,
                func.count(func.distinct(KnowledgeDocument.id)).label("doc_count"),
                func.coalesce(func.sum(KnowledgeDocument.chunk_count), 0).label("chunk_sum"),
            )
            .outerjoin(KnowledgeDocument, KnowledgeDocument.knowledge_base_id == KnowledgeBase.id)
            .where(KnowledgeBase.organization_id == organization_id)
            .group_by(KnowledgeBase.id)
            .order_by(KnowledgeBase.created_at.desc())
        )
        rows = (await self.db.execute(stmt)).all()
        responses = []
        for kb, doc_count, chunk_sum in rows:
            responses.append(
                KnowledgeBaseResponse(
                    id=kb.id,
                    organization_id=kb.organization_id,
                    name=kb.name,
                    description=kb.description,
                    document_count=int(doc_count),
                    total_chunks=int(chunk_sum),
                    created_at=kb.created_at,
                    updated_at=kb.updated_at,
                )
            )
        return responses

    async def get_knowledge_base(self, organization_id: str, kb_id: str) -> KnowledgeBaseResponse:
        stmt = (
            select(
                KnowledgeBase,
                func.count(func.distinct(KnowledgeDocument.id)).label("doc_count"),
                func.coalesce(func.sum(KnowledgeDocument.chunk_count), 0).label("chunk_sum"),
            )
            .outerjoin(KnowledgeDocument, KnowledgeDocument.knowledge_base_id == KnowledgeBase.id)
            .where(KnowledgeBase.id == kb_id, KnowledgeBase.organization_id == organization_id)
            .group_by(KnowledgeBase.id)
        )
        row = (await self.db.execute(stmt)).first()
        if not row:
            raise NotFoundError("Knowledge Base not found")
        kb, doc_count, chunk_sum = row
        return KnowledgeBaseResponse(
            id=kb.id,
            organization_id=kb.organization_id,
            name=kb.name,
            description=kb.description,
            document_count=int(doc_count),
            total_chunks=int(chunk_sum),
            created_at=kb.created_at,
            updated_at=kb.updated_at,
        )

    async def create_knowledge_base(self, organization_id: str, data: KnowledgeBaseCreate) -> KnowledgeBaseResponse:
        kb = KnowledgeBase(
            id=new_id(),
            organization_id=organization_id,
            name=data.name,
            description=data.description,
        )
        self.db.add(kb)
        await self.db.commit()
        return await self.get_knowledge_base(organization_id, kb.id)

    async def update_knowledge_base(
        self, organization_id: str, kb_id: str, data: KnowledgeBaseUpdate
    ) -> KnowledgeBaseResponse:
        stmt = select(KnowledgeBase).where(KnowledgeBase.id == kb_id, KnowledgeBase.organization_id == organization_id)
        kb = (await self.db.execute(stmt)).scalar_one_or_none()
        if not kb:
            raise NotFoundError("Knowledge Base not found")

        if data.name is not None:
            kb.name = data.name
        if data.description is not None:
            kb.description = data.description

        kb.updated_at = utcnow()
        await self.db.commit()
        return await self.get_knowledge_base(organization_id, kb.id)

    async def delete_knowledge_base(self, organization_id: str, kb_id: str) -> None:
        stmt = select(KnowledgeBase).where(KnowledgeBase.id == kb_id, KnowledgeBase.organization_id == organization_id)
        kb = (await self.db.execute(stmt)).scalar_one_or_none()
        if not kb:
            raise NotFoundError("Knowledge Base not found")
        await self.db.delete(kb)
        await self.db.commit()

    # ── Documents ──────────────────────────────────────────────────────────

    async def list_documents(self, organization_id: str, kb_id: str) -> list[DocumentResponse]:
        await self.get_knowledge_base(organization_id, kb_id)
        stmt = (
            select(KnowledgeDocument)
            .where(KnowledgeDocument.knowledge_base_id == kb_id)
            .order_by(KnowledgeDocument.created_at.desc())
        )
        docs = (await self.db.execute(stmt)).scalars().all()
        return [DocumentResponse.model_validate(d) for d in docs]

    async def get_document(self, organization_id: str, kb_id: str, doc_id: str) -> KnowledgeDocument:
        await self.get_knowledge_base(organization_id, kb_id)
        stmt = select(KnowledgeDocument).where(
            KnowledgeDocument.id == doc_id, KnowledgeDocument.knowledge_base_id == kb_id
        )
        doc = (await self.db.execute(stmt)).scalar_one_or_none()
        if not doc:
            raise NotFoundError("Document not found")
        return doc

    def _try_upload_to_s3(
        self,
        *,
        organization_id: str,
        kb_id: str,
        doc_id: str,
        filename: str,
        file_bytes: bytes,
        content_type: str | None,
    ) -> tuple[str, str]:
        """Upload raw document to S3; falls back to s3:// reference if credentials are not configured in dev."""
        safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", filename)[:120] or "document"
        s3_key = f"kb/{organization_id}/{kb_id}/{doc_id}/{safe_name}"
        s3_uri = f"s3://{settings.AWS_S3_BUCKET}/{s3_key}"

        if settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY:
            try:
                import boto3  # type: ignore[import-not-found]

                s3_client = boto3.client(
                    "s3",
                    region_name=settings.AWS_REGION,
                    aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
                    aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY.get_secret_value(),
                )
                put_kwargs: dict = {
                    "Bucket": settings.AWS_S3_BUCKET,
                    "Key": s3_key,
                    "Body": file_bytes,
                }
                if content_type:
                    put_kwargs["ContentType"] = content_type
                s3_client.put_object(**put_kwargs)
                file_url = f"https://{settings.AWS_S3_BUCKET}.s3.{settings.AWS_REGION}.amazonaws.com/{s3_key}"
                return s3_key, file_url
            except Exception as exc:
                logger.warning("S3 upload skipped/failed in current environment (%s); storing locally", exc)

        return s3_key, s3_uri

    async def ingest_uploaded_file(
        self,
        organization_id: str,
        kb_id: str,
        *,
        filename: str,
        file_bytes: bytes,
        content_type: str | None = None,
        title: str | None = None,
    ) -> DocumentResponse:
        await self.get_knowledge_base(organization_id, kb_id)

        if not file_bytes:
            raise AppError("Uploaded file is empty", code="EMPTY_FILE")
        if len(file_bytes) > MAX_UPLOAD_BYTES:
            raise AppError("Uploaded file exceeds 20 MB limit", code="FILE_TOO_LARGE")

        ext = (filename.rsplit(".", 1)[-1].lower() if "." in filename else "").strip()
        if ext not in {"pdf", "docx", "txt", "md", "csv"}:
            raise AppError(
                f"Unsupported file extension '.{ext}'. Supported formats: .pdf, .docx, .txt, .md, .csv",
                code="UNSUPPORTED_FILE_TYPE",
            )

        doc_id = new_id()
        doc_title = (title or filename or "Uploaded Document").strip()[:500]
        s3_key, file_url = self._try_upload_to_s3(
            organization_id=organization_id,
            kb_id=kb_id,
            doc_id=doc_id,
            filename=filename,
            file_bytes=file_bytes,
            content_type=content_type,
        )

        # Extract text based on extension
        if ext == "pdf":
            extracted_text = _extract_pdf_text(file_bytes)
        elif ext == "docx":
            extracted_text = _extract_docx_text(file_bytes)
        else:
            try:
                extracted_text = file_bytes.decode("utf-8-sig").strip()
            except UnicodeDecodeError:
                extracted_text = file_bytes.decode("latin-1", errors="ignore").strip()

        doc = KnowledgeDocument(
            id=doc_id,
            knowledge_base_id=kb_id,
            type=KnowledgeDocumentType.FILE,
            title=doc_title,
            file_url=file_url,
            file_s3_key=s3_key,
            raw_content=extracted_text,
            status=KnowledgeDocumentStatus.PROCESSING,
        )
        self.db.add(doc)
        await self.db.commit()

        # If Celery embedding task exists (Track B) and local embedder is not initialized, queue async
        try:
            raw_chunks = chunk_text(extracted_text)
            if not raw_chunks:
                doc.status = KnowledgeDocumentStatus.READY
                doc.chunk_count = 0
                await self.db.commit()
                return DocumentResponse.model_validate(doc)

            embeddings = await ai_registry.embeddings.embed(raw_chunks)
            chunk_inputs = [
                ChunkInput(content=text_str, embedding=emb, metadata={"title": doc_title, "filename": filename})
                for text_str, emb in zip(raw_chunks, embeddings)
            ]
            await replace_document_chunks(
                self.db,
                organization_id=organization_id,
                document_id=doc.id,
                chunks=chunk_inputs,
            )
            await self.db.refresh(doc)
            return DocumentResponse.model_validate(doc)
        except Exception as exc:
            # Check if Track B Celery task is available to process asynchronously
            try:
                from app.tasks.embedding_tasks import process_document  # type: ignore[import-not-found]

                process_document.delay(doc.id)
                doc.status = KnowledgeDocumentStatus.PENDING
                await self.db.commit()
                await self.db.refresh(doc)
                return DocumentResponse.model_validate(doc)
            except Exception:
                pass

            doc.status = KnowledgeDocumentStatus.FAILED
            doc.error_message = str(exc)
            await self.db.commit()
            raise AppError(f"Failed to ingest file document: {exc}", code="INGESTION_FAILED") from exc

    async def ingest_text_document(
        self,
        organization_id: str,
        kb_id: str,
        data: DocumentCreateText,
    ) -> DocumentResponse:
        await self.get_knowledge_base(organization_id, kb_id)

        doc = KnowledgeDocument(
            id=new_id(),
            knowledge_base_id=kb_id,
            type=data.type,
            title=data.title,
            raw_content=data.raw_content,
            status=KnowledgeDocumentStatus.PROCESSING,
        )
        self.db.add(doc)
        await self.db.commit()

        # Ingest: Chunk -> Embed -> Save atomically
        try:
            raw_chunks = chunk_text(data.raw_content)
            if not raw_chunks:
                doc.status = KnowledgeDocumentStatus.READY
                doc.chunk_count = 0
                await self.db.commit()
                return DocumentResponse.model_validate(doc)

            embeddings = await ai_registry.embeddings.embed(raw_chunks)
            chunk_inputs = [
                ChunkInput(content=text_str, embedding=emb, metadata={"title": data.title})
                for text_str, emb in zip(raw_chunks, embeddings)
            ]
            await replace_document_chunks(
                self.db,
                organization_id=organization_id,
                document_id=doc.id,
                chunks=chunk_inputs,
            )
            await self.db.refresh(doc)
            return DocumentResponse.model_validate(doc)
        except Exception as exc:
            doc.status = KnowledgeDocumentStatus.FAILED
            doc.error_message = str(exc)
            await self.db.commit()
            raise AppError(f"Failed to ingest document: {exc}", code="INGESTION_FAILED") from exc

    async def ingest_url_document(
        self,
        organization_id: str,
        kb_id: str,
        data: DocumentCreateUrl,
    ) -> DocumentResponse:
        await self.get_knowledge_base(organization_id, kb_id)

        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                resp = await client.get(data.source_url)
                resp.raise_for_status()
                html_text = resp.text
                plain_text = re.sub(r"<[^>]+>", " ", html_text)
                plain_text = re.sub(r"\s+", " ", plain_text).strip()
        except Exception as exc:
            raise AppError(f"Could not fetch URL: {exc}", code="URL_FETCH_FAILED") from exc

        return await self.ingest_text_document(
            organization_id,
            kb_id,
            DocumentCreateText(
                title=data.title,
                raw_content=plain_text,
                type=KnowledgeDocumentType.URL,
            ),
        )

    async def delete_document(self, organization_id: str, kb_id: str, doc_id: str) -> None:
        doc = await self.get_document(organization_id, kb_id, doc_id)
        await self.db.delete(doc)
        await self.db.commit()

    async def list_chunks(self, organization_id: str, kb_id: str, doc_id: str) -> list[KnowledgeChunk]:
        await self.get_document(organization_id, kb_id, doc_id)
        stmt = (
            select(KnowledgeChunk)
            .where(KnowledgeChunk.knowledge_document_id == doc_id)
            .order_by(KnowledgeChunk.chunk_index.asc())
        )
        return list((await self.db.execute(stmt)).scalars().all())

    # ── Semantic Search ────────────────────────────────────────────────────

    async def search(
        self,
        organization_id: str,
        query: str,
        *,
        agent_id: str | None = None,
        kb_id: str | None = None,
        top_k: int = 3,
    ) -> KnowledgeSearchResponse:
        query_vec = await ai_registry.embeddings.embed_query(query)

        if agent_id:
            search_sql = text("""
                SELECT kc.id AS chunk_id, kd.id AS document_id, kd.title AS document_title,
                       kc.content AS content, kc.metadata_ AS metadata,
                       kc.embedding <=> CAST(:query_vec AS vector) AS distance
                FROM knowledge_chunks kc
                JOIN knowledge_documents kd ON kd.id = kc.knowledge_document_id
                JOIN knowledge_bases kb ON kb.id = kd.knowledge_base_id
                JOIN agent_knowledge_bases akb ON akb.knowledge_base_id = kb.id
                WHERE akb.agent_id = :agent_id
                  AND kb.organization_id = :org_id
                  AND kd.status = 'READY'
                ORDER BY kc.embedding <=> CAST(:query_vec AS vector)
                LIMIT :top_k
            """)
            params = {"agent_id": agent_id, "org_id": organization_id, "query_vec": list(query_vec), "top_k": top_k}
        elif kb_id:
            search_sql = text("""
                SELECT kc.id AS chunk_id, kd.id AS document_id, kd.title AS document_title,
                       kc.content AS content, kc.metadata_ AS metadata,
                       kc.embedding <=> CAST(:query_vec AS vector) AS distance
                FROM knowledge_chunks kc
                JOIN knowledge_documents kd ON kd.id = kc.knowledge_document_id
                JOIN knowledge_bases kb ON kb.id = kd.knowledge_base_id
                WHERE kb.id = :kb_id
                  AND kb.organization_id = :org_id
                  AND kd.status = 'READY'
                ORDER BY kc.embedding <=> CAST(:query_vec AS vector)
                LIMIT :top_k
            """)
            params = {"kb_id": kb_id, "org_id": organization_id, "query_vec": list(query_vec), "top_k": top_k}
        else:
            search_sql = text("""
                SELECT kc.id AS chunk_id, kd.id AS document_id, kd.title AS document_title,
                       kc.content AS content, kc.metadata_ AS metadata,
                       kc.embedding <=> CAST(:query_vec AS vector) AS distance
                FROM knowledge_chunks kc
                JOIN knowledge_documents kd ON kd.id = kc.knowledge_document_id
                JOIN knowledge_bases kb ON kb.id = kd.knowledge_base_id
                WHERE kb.organization_id = :org_id
                  AND kd.status = 'READY'
                ORDER BY kc.embedding <=> CAST(:query_vec AS vector)
                LIMIT :top_k
            """)
            params = {"org_id": organization_id, "query_vec": list(query_vec), "top_k": top_k}

        result = await self.db.execute(search_sql, params)
        hits = [
            KnowledgeSearchHit(
                chunk_id=row.chunk_id,
                document_id=row.document_id,
                document_title=row.document_title,
                content=row.content,
                distance=float(row.distance),
                metadata=row.metadata,
            )
            for row in result
        ]
        return KnowledgeSearchResponse(query=query, results=hits)
