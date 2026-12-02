"""Pydantic schemas for Contacts, Exotel line configurations, and DNC suppression lists."""

from datetime import datetime
from typing import Any
from pydantic import EmailStr, Field

from app.models.enums import CarrierStatus, ContactStatus
from app.schemas.common import APIModel

E164_PATTERN = r"^\+[1-9][0-9]{7,14}$"


class ExotelLineCreate(APIModel):
    virtual_number: str = Field(..., max_length=20, description="Assigned ExoPhone virtual line")
    caller_id: str | None = Field(None, max_length=20)
    call_flow_id: str | None = Field(None, max_length=100)
    circle: str | None = Field(None, max_length=50, description="Telecom circle e.g. MH, DL, KA, TN")
    carrier_status: CarrierStatus = CarrierStatus.ACTIVE
    metadata_: dict[str, Any] | None = None


class ExotelLineResponse(APIModel):
    id: str
    contact_id: str
    exotel_contact_sid: str | None = None
    virtual_number: str
    caller_id: str | None = None
    call_flow_id: str | None = None
    circle: str | None = None
    carrier_status: CarrierStatus
    metadata_: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime


class ContactCreateRequest(APIModel):
    phone_number: str = Field(..., pattern=E164_PATTERN, description="E.164 international format e.g. +919876543210")
    name: str | None = Field(None, max_length=255)
    email: EmailStr | None = None
    company: str | None = Field(None, max_length=255)
    tags: list[str] = Field(default_factory=list)
    custom_fields: dict[str, Any] | None = None
    source: str | None = Field("api", max_length=100)
    status: ContactStatus = ContactStatus.ACTIVE
    exotel_line: ExotelLineCreate | None = None


class ContactUpdateRequest(APIModel):
    name: str | None = Field(None, max_length=255)
    email: EmailStr | None = None
    company: str | None = Field(None, max_length=255)
    tags: list[str] | None = None
    custom_fields: dict[str, Any] | None = None
    status: ContactStatus | None = None


class ContactResponse(APIModel):
    id: str
    organization_id: str
    name: str | None
    phone_number: str
    email: str | None
    company: str | None
    tags: list[str] = []
    custom_fields: dict[str, Any] | None = None
    source: str | None
    status: ContactStatus
    created_at: datetime
    updated_at: datetime
    exotel_lines: list[ExotelLineResponse] = []


class ContactListResponse(APIModel):
    items: list[ContactResponse]
    total: int
    page: int
    page_size: int


class BulkContactItem(APIModel):
    phone_number: str = Field(..., pattern=E164_PATTERN)
    name: str | None = None
    email: EmailStr | None = None
    company: str | None = None
    tags: list[str] = Field(default_factory=list)
    custom_fields: dict[str, Any] | None = None


class BulkImportRequest(APIModel):
    contacts: list[BulkContactItem] = Field(..., min_length=1, max_length=5000)
    default_tags: list[str] = Field(default_factory=list)


class BulkImportResponse(APIModel):
    total_received: int
    imported_count: int
    updated_count: int
    skipped_dnc_count: int
    errors: list[str] = []


class SuppressionCreateRequest(APIModel):
    phone_number: str = Field(..., pattern=E164_PATTERN)
    reason: str | None = Field(None, description="Reason for adding to Do-Not-Call list")


class SuppressionResponse(APIModel):
    id: str
    organization_id: str
    phone_number: str
    reason: str | None
    created_at: datetime
