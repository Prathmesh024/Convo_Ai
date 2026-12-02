"""Contacts and DNC suppression endpoints (/api/v1/contacts)."""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile, status

from app.api.deps import CurrentUser, DbSession, RedisClient, require_permission
from app.core.exceptions import AppError
from app.models.enums import ContactStatus
from app.schemas.contact import (
    BulkImportRequest,
    BulkImportResponse,
    ContactCreateRequest,
    ContactListResponse,
    ContactResponse,
    ContactUpdateRequest,
    SuppressionCreateRequest,
    SuppressionResponse,
)
from app.services.contact_service import ContactService
from app.services.plan_limit_service import PlanLimitService

router = APIRouter(prefix="/contacts", tags=["Contacts & DNC"])

CanRead = [Depends(require_permission("contacts", "read"))]
CanWrite = [Depends(require_permission("contacts", "write"))]
CanDelete = [Depends(require_permission("contacts", "delete"))]


def get_contact_service(db: DbSession) -> ContactService:
    return ContactService(db)


Service = Annotated[ContactService, Depends(get_contact_service)]


@router.get("", response_model=ContactListResponse, dependencies=CanRead, summary="List organization contacts")
async def list_contacts(
    current_user: CurrentUser,
    service: Service,
    tag: str | None = Query(None, description="Filter by tag"),
    campaign_id: str | None = Query(None, description="Filter by campaign enrollment"),
    search: str | None = Query(None, description="Search by name or phone number"),
    status_filter: ContactStatus | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> ContactListResponse:
    contacts, total = await service.list_contacts(
        current_user.organization_id,
        tag=tag,
        campaign_id=campaign_id,
        search=search,
        status=status_filter,
        page=page,
        page_size=page_size,
    )
    return ContactListResponse(
        items=[ContactResponse.model_validate(c) for c in contacts],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=ContactResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Create a single contact")
async def create_contact(
    payload: ContactCreateRequest,
    current_user: CurrentUser,
    service: Service,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
) -> ContactResponse:
    guard = PlanLimitService(db, redis)
    # 1. Subscription status guard
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning
    # 2. Plan limit: max_contacts (adding 1 contact)
    await guard.check_contacts(current_user.organization_id, incoming_count=1)

    contact = await service.create_contact(current_user.organization_id, payload)
    request.state.audit_action = "contact.create"
    request.state.audit_resource = ("contact", contact.id)
    return ContactResponse.model_validate(contact)


@router.get("/{contact_id}", response_model=ContactResponse, dependencies=CanRead, summary="Get a contact by ID")
async def get_contact(contact_id: str, current_user: CurrentUser, service: Service) -> ContactResponse:
    contact = await service.get_contact(current_user.organization_id, contact_id)
    return ContactResponse.model_validate(contact)


@router.put("/{contact_id}", response_model=ContactResponse, dependencies=CanWrite, summary="Update a contact")
async def update_contact(
    contact_id: str,
    payload: ContactUpdateRequest,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> ContactResponse:
    contact = await service.update_contact(current_user.organization_id, contact_id, payload)
    request.state.audit_action = "contact.update"
    request.state.audit_resource = ("contact", contact.id)
    return ContactResponse.model_validate(contact)


@router.delete("/{contact_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=CanDelete, summary="Soft-delete a contact")
async def delete_contact(
    contact_id: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> Response:
    await service.delete_contact(current_user.organization_id, contact_id)
    request.state.audit_action = "contact.delete"
    request.state.audit_resource = ("contact", contact_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/import", response_model=BulkImportResponse, dependencies=CanWrite, summary="Bulk import contacts via JSON or multipart CSV (checks DNC list)")
async def bulk_import_contacts(
    current_user: CurrentUser,
    service: Service,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
) -> BulkImportResponse:
    guard = PlanLimitService(db, redis)
    # 1. Subscription status guard
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning

    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type:
        form = await request.form()
        upload = form.get("file")
        if upload is None or not hasattr(upload, "read"):
            raise AppError("Multipart import requires a 'file' field containing a CSV", code="MISSING_CSV_FILE")
        raw_bytes = await upload.read()  # type: ignore[union-attr]
        raw_tags = str(form.get("default_tags") or "")
        default_tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
        items, parse_errors = ContactService.parse_csv_contacts(raw_bytes, default_tags=default_tags)
        total_received = len(items) + len(parse_errors)
        if not items:
            return BulkImportResponse(
                total_received=total_received,
                imported_count=0,
                updated_count=0,
                skipped_dnc_count=0,
                errors=parse_errors or ["No valid contacts found in CSV"],
            )
        await guard.check_contacts(current_user.organization_id, incoming_count=len(items))
        payload = BulkImportRequest(contacts=items, default_tags=default_tags)
        result = await service.bulk_import(
            current_user.organization_id,
            payload,
            initial_errors=parse_errors,
            total_received_override=total_received,
        )
    else:
        body = await request.json()
        payload = BulkImportRequest.model_validate(body)
        incoming_count = len(payload.contacts)
        if incoming_count > 0:
            await guard.check_contacts(current_user.organization_id, incoming_count=incoming_count)
        result = await service.bulk_import(current_user.organization_id, payload)

    request.state.audit_action = "contacts.bulk_import"
    request.state.audit_resource = ("contacts", f"imported:{result.imported_count}")
    return result


@router.post("/import-csv", response_model=BulkImportResponse, dependencies=CanWrite, summary="Upload CSV file to bulk import contacts")
async def bulk_import_contacts_csv(
    current_user: CurrentUser,
    service: Service,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
    file: UploadFile = File(..., description="CSV file with phone_number, name, email, company, tags"),
    default_tags: str | None = Form(None, description="Comma-separated tags to apply to all imported contacts"),
) -> BulkImportResponse:
    guard = PlanLimitService(db, redis)
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning

    raw_bytes = await file.read()
    tag_list = [t.strip() for t in (default_tags or "").split(",") if t.strip()]
    items, parse_errors = ContactService.parse_csv_contacts(raw_bytes, default_tags=tag_list)
    total_received = len(items) + len(parse_errors)
    if not items:
        return BulkImportResponse(
            total_received=total_received,
            imported_count=0,
            updated_count=0,
            skipped_dnc_count=0,
            errors=parse_errors or ["No valid contacts found in CSV"],
        )

    await guard.check_contacts(current_user.organization_id, incoming_count=len(items))
    payload = BulkImportRequest(contacts=items, default_tags=tag_list)
    result = await service.bulk_import(
        current_user.organization_id,
        payload,
        initial_errors=parse_errors,
        total_received_override=total_received,
    )
    request.state.audit_action = "contacts.bulk_import"
    request.state.audit_resource = ("contacts", f"imported:{result.imported_count}")
    return result


# ── Suppression (Do-Not-Call) List ─────────────────────────────────────────


@router.get("/suppression/list", response_model=list[SuppressionResponse], dependencies=CanRead, summary="List DNC suppressed phone numbers")
async def list_suppression_entries(
    current_user: CurrentUser,
    service: Service,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
) -> list[SuppressionResponse]:
    entries, _ = await service.list_suppression(current_user.organization_id, page=page, page_size=page_size)
    return [SuppressionResponse.model_validate(e) for e in entries]


@router.post("/suppression", response_model=SuppressionResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Add a phone number to the DNC suppression list")
async def add_suppression_entry(
    payload: SuppressionCreateRequest,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> SuppressionResponse:
    entry = await service.add_suppression(current_user.organization_id, payload.phone_number, payload.reason)
    request.state.audit_action = "suppression.add"
    request.state.audit_resource = ("suppression", entry.id)
    return SuppressionResponse.model_validate(entry)


@router.delete("/suppression/{phone_number}", status_code=status.HTTP_204_NO_CONTENT, dependencies=CanDelete, summary="Remove a phone number from the DNC list")
async def remove_suppression_entry(
    phone_number: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> Response:
    await service.remove_suppression(current_user.organization_id, phone_number)
    request.state.audit_action = "suppression.remove"
    request.state.audit_resource = ("suppression", phone_number)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
