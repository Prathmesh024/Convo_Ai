"""Knowledge Base and Document management endpoints (/api/v1/knowledge)."""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile, status

from app.api.deps import CurrentUser, DbSession, RedisClient, require_permission
from app.schemas.knowledge import (
    ChunkResponse,
    DocumentCreateText,
    DocumentCreateUrl,
    DocumentResponse,
    KnowledgeBaseCreate,
    KnowledgeBaseResponse,
    KnowledgeBaseUpdate,
    KnowledgeSearchRequest,
    KnowledgeSearchResponse,
)
from app.services.knowledge_service import KnowledgeService
from app.services.plan_limit_service import PlanLimitService

router = APIRouter(prefix="/knowledge", tags=["Knowledge Base & RAG"])

CanRead = [Depends(require_permission("knowledge", "read"))]
CanWrite = [Depends(require_permission("knowledge", "write"))]
CanDelete = [Depends(require_permission("knowledge", "delete"))]


def get_kb_service(db: DbSession) -> KnowledgeService:
    return KnowledgeService(db)


Service = Annotated[KnowledgeService, Depends(get_kb_service)]


@router.get("", response_model=list[KnowledgeBaseResponse], dependencies=CanRead, summary="List all knowledge bases")
async def list_knowledge_bases(current_user: CurrentUser, service: Service) -> list[KnowledgeBaseResponse]:
    return await service.list_knowledge_bases(current_user.organization_id)


@router.post("", response_model=KnowledgeBaseResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Create a new knowledge base")
async def create_knowledge_base(
    payload: KnowledgeBaseCreate,
    current_user: CurrentUser,
    service: Service,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
) -> KnowledgeBaseResponse:
    guard = PlanLimitService(db, redis)
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning
    await guard.check_knowledge_bases(current_user.organization_id)

    kb = await service.create_knowledge_base(current_user.organization_id, payload)
    request.state.audit_action = "knowledge_base.create"
    request.state.audit_resource = ("knowledge_base", kb.id)
    return kb


@router.get("/{kb_id}", response_model=KnowledgeBaseResponse, dependencies=CanRead, summary="Get knowledge base details")
async def get_knowledge_base(kb_id: str, current_user: CurrentUser, service: Service) -> KnowledgeBaseResponse:
    return await service.get_knowledge_base(current_user.organization_id, kb_id)


@router.put("/{kb_id}", response_model=KnowledgeBaseResponse, dependencies=CanWrite, summary="Update a knowledge base")
async def update_knowledge_base(
    kb_id: str,
    payload: KnowledgeBaseUpdate,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> KnowledgeBaseResponse:
    kb = await service.update_knowledge_base(current_user.organization_id, kb_id, payload)
    request.state.audit_action = "knowledge_base.update"
    request.state.audit_resource = ("knowledge_base", kb.id)
    return kb


@router.delete("/{kb_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=CanDelete, summary="Delete a knowledge base")
async def delete_knowledge_base(
    kb_id: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> Response:
    await service.delete_knowledge_base(current_user.organization_id, kb_id)
    request.state.audit_action = "knowledge_base.delete"
    request.state.audit_resource = ("knowledge_base", kb_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── Documents ──────────────────────────────────────────────────────────────


@router.get("/{kb_id}/documents", response_model=list[DocumentResponse], dependencies=CanRead, summary="List documents in a knowledge base")
async def list_documents(kb_id: str, current_user: CurrentUser, service: Service) -> list[DocumentResponse]:
    return await service.list_documents(current_user.organization_id, kb_id)


@router.post("/{kb_id}/documents", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Upload PDF, DOCX, TXT, or CSV document to knowledge base")
async def upload_document(
    kb_id: str,
    current_user: CurrentUser,
    service: Service,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
    file: UploadFile = File(..., description="Document file (.pdf, .docx, .txt, .md, .csv)"),
    title: str | None = Form(None, description="Optional custom document title"),
) -> DocumentResponse:
    guard = PlanLimitService(db, redis)
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning

    file_bytes = await file.read()
    doc = await service.ingest_uploaded_file(
        current_user.organization_id,
        kb_id,
        filename=file.filename or "document.txt",
        file_bytes=file_bytes,
        content_type=file.content_type,
        title=title,
    )
    request.state.audit_action = "knowledge_document.upload_file"
    request.state.audit_resource = ("knowledge_document", doc.id)
    return doc


@router.post("/{kb_id}/documents/text", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Ingest raw text or FAQ document")
async def ingest_text(
    kb_id: str,
    payload: DocumentCreateText,
    current_user: CurrentUser,
    service: Service,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
) -> DocumentResponse:
    guard = PlanLimitService(db, redis)
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning

    doc = await service.ingest_text_document(current_user.organization_id, kb_id, payload)
    request.state.audit_action = "knowledge_document.ingest_text"
    request.state.audit_resource = ("knowledge_document", doc.id)
    return doc


@router.post("/{kb_id}/documents/url", response_model=DocumentResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Ingest web page URL")
async def ingest_url(
    kb_id: str,
    payload: DocumentCreateUrl,
    current_user: CurrentUser,
    service: Service,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
) -> DocumentResponse:
    guard = PlanLimitService(db, redis)
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning

    doc = await service.ingest_url_document(current_user.organization_id, kb_id, payload)
    request.state.audit_action = "knowledge_document.ingest_url"
    request.state.audit_resource = ("knowledge_document", doc.id)
    return doc


@router.delete("/{kb_id}/documents/{doc_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=CanDelete, summary="Delete a document")
async def delete_document(
    kb_id: str,
    doc_id: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> Response:
    await service.delete_document(current_user.organization_id, kb_id, doc_id)
    request.state.audit_action = "knowledge_document.delete"
    request.state.audit_resource = ("knowledge_document", doc_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{kb_id}/documents/{doc_id}/chunks", response_model=list[ChunkResponse], dependencies=CanRead, summary="Inspect document chunks and vector index")
async def list_chunks(kb_id: str, doc_id: str, current_user: CurrentUser, service: Service) -> list[ChunkResponse]:
    chunks = await service.list_chunks(current_user.organization_id, kb_id, doc_id)
    return [ChunkResponse.model_validate(c) for c in chunks]


# ── Search Test ────────────────────────────────────────────────────────────


@router.post("/search", response_model=KnowledgeSearchResponse, dependencies=CanRead, summary="Test semantic vector search")
async def search_knowledge(
    payload: KnowledgeSearchRequest,
    current_user: CurrentUser,
    service: Service,
) -> KnowledgeSearchResponse:
    return await service.search(
        current_user.organization_id,
        payload.query,
        agent_id=payload.agent_id,
        kb_id=payload.knowledge_base_id,
        top_k=payload.top_k,
    )
