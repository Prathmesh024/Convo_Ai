"""Pydantic schemas for Knowledge Bases and Documents."""

from datetime import datetime
from typing import Any
from pydantic import Field, HttpUrl

from app.models.enums import KnowledgeDocumentStatus, KnowledgeDocumentType
from app.schemas.common import APIModel


class KnowledgeBaseCreate(APIModel):
    name: str = Field(..., min_length=2, max_length=255)
    description: str | None = None


class KnowledgeBaseUpdate(APIModel):
    name: str | None = Field(None, min_length=2, max_length=255)
    description: str | None = None


class KnowledgeBaseResponse(APIModel):
    id: str
    organization_id: str
    name: str
    description: str | None
    document_count: int = 0
    total_chunks: int = 0
    created_at: datetime
    updated_at: datetime


class DocumentCreateText(APIModel):
    title: str = Field(..., min_length=1, max_length=500)
    raw_content: str = Field(..., min_length=10, description="The article, FAQ, or text to ingest")
    type: KnowledgeDocumentType = KnowledgeDocumentType.TEXT


class DocumentCreateUrl(APIModel):
    title: str = Field(..., min_length=1, max_length=500)
    source_url: str = Field(..., description="Webpage or online documentation URL")


class DocumentResponse(APIModel):
    id: str
    knowledge_base_id: str
    type: KnowledgeDocumentType
    title: str
    source_url: str | None = None
    file_url: str | None = None
    file_s3_key: str | None = None
    status: KnowledgeDocumentStatus
    error_message: str | None = None
    chunk_count: int
    created_at: datetime
    updated_at: datetime


class ChunkResponse(APIModel):
    id: str
    chunk_index: int
    content: str
    metadata_: dict[str, Any] | None = None
    created_at: datetime


class KnowledgeSearchRequest(APIModel):
    query: str = Field(..., min_length=1, description="Question or phrase to search")
    agent_id: str | None = Field(None, description="Optional: Search only KBs attached to this agent")
    knowledge_base_id: str | None = Field(None, description="Optional: Search specifically inside this KB")
    top_k: int = Field(3, ge=1, le=10)


class KnowledgeSearchHit(APIModel):
    chunk_id: str
    document_id: str
    document_title: str
    content: str
    distance: float
    metadata: dict[str, Any] | None = None


class KnowledgeSearchResponse(APIModel):
    query: str
    results: list[KnowledgeSearchHit]
