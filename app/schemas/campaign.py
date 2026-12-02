"""Pydantic schemas for Campaigns and Campaign Contacts."""

from datetime import date, datetime, time
from typing import Any
from pydantic import Field

from app.models.enums import CampaignContactStatus, CampaignStatus
from app.schemas.common import APIModel


class CampaignCreateRequest(APIModel):
    name: str = Field(..., min_length=2, max_length=255)
    description: str | None = None
    agent_id: str = Field(..., description="ID of the voice agent to speak during calls")
    phone_number_id: str = Field(..., description="Outbound caller ID phone number")
    start_date: date | None = None
    start_time: time | None = None
    timezone: str = "Asia/Kolkata"
    calling_days: list[str] = Field(default_factory=lambda: ["mon", "tue", "wed", "thu", "fri"])
    calling_window_start: time | None = None
    calling_window_end: time | None = None
    max_concurrency: int = Field(5, ge=1, le=50, description="Max simultaneous active outbound calls")
    retry_config: dict[str, Any] = Field(default_factory=lambda: {"max_retries": 2, "interval_min": 30})


class CampaignUpdateRequest(APIModel):
    name: str | None = Field(None, min_length=2, max_length=255)
    description: str | None = None
    agent_id: str | None = None
    phone_number_id: str | None = None
    start_date: date | None = None
    start_time: time | None = None
    timezone: str | None = None
    calling_days: list[str] | None = None
    calling_window_start: time | None = None
    calling_window_end: time | None = None
    max_concurrency: int | None = Field(None, ge=1, le=50)
    retry_config: dict[str, Any] | None = None


class CampaignResponse(APIModel):
    id: str
    organization_id: str
    name: str
    description: str | None
    agent_id: str
    phone_number_id: str
    status: CampaignStatus
    start_date: date | None
    start_time: time | None
    timezone: str
    calling_days: list[str]
    calling_window_start: time | None
    calling_window_end: time | None
    max_concurrency: int
    retry_config: dict[str, Any]
    total_contacts: int
    completed_contacts: int
    created_at: datetime
    updated_at: datetime


class CampaignListResponse(APIModel):
    items: list[CampaignResponse]
    total: int
    page: int
    page_size: int


class EnrollContactsRequest(APIModel):
    contact_ids: list[str] | None = Field(None, description="Explicit list of contact IDs to enroll")
    tags: list[str] | None = Field(None, description="Enroll all organization contacts that match these tags")


class EnrollContactsResponse(APIModel):
    enrolled_count: int
    skipped_count: int
    total_contacts: int


class CampaignContactResponse(APIModel):
    id: str
    campaign_id: str
    contact_id: str
    status: CampaignContactStatus
    attempt_count: int
    next_attempt_at: datetime | None
    call_id: str | None
    contact_name: str | None = None
    contact_phone: str | None = None
    created_at: datetime


class CampaignFunnel(APIModel):
    dialed: int = 0
    connected: int = 0
    completed: int = 0
    payment_agreed: int = 0
    disputed: int = 0


class CampaignProgressResponse(APIModel):
    campaign_id: str
    status: CampaignStatus
    total_contacts: int
    completed_contacts: int
    queued_contacts: int
    dialing_contacts: int
    failed_contacts: int
    progress_percentage: float
    connect_rate: float = 0.0
    funnel: CampaignFunnel = Field(default_factory=CampaignFunnel)

