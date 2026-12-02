"""Pydantic schemas for Calls, Transcripts, and Post-Call Analysis."""

from datetime import datetime
from typing import Any
from pydantic import Field

from app.models.enums import CallDirection, CallStatus, Sentiment
from app.schemas.common import APIModel

E164_PATTERN = r"^\+[1-9][0-9]{7,14}$"


class OutboundCallRequest(APIModel):
    agent_id: str = Field(..., description="Agent to conduct the call")
    to_number: str = Field(..., pattern=E164_PATTERN, description="Destination phone number (E.164)")
    phone_number_id: str | None = Field(None, description="Optional: specific outbound number ID")
    contact_id: str | None = Field(None, description="Optional: link to existing contact")


class CallTranscriptResponse(APIModel):
    raw_transcript: str | None = None
    turns: list[dict[str, Any]] = []


class CallAnalysisResponse(APIModel):
    summary: str | None = None
    sentiment: Sentiment | None = None
    disposition: str | None = None
    extracted_data: dict[str, Any] | None = None
    next_action: str | None = None
    created_at: datetime | None = None


class CallResponse(APIModel):
    id: str
    organization_id: str
    agent_id: str
    contact_id: str | None = None
    campaign_id: str | None = None
    phone_number_id: str
    direction: CallDirection
    status: CallStatus
    from_number: str
    to_number: str
    telephony_call_sid: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_sec: int | None = None
    recording_url: str | None = None
    end_reason: str | None = None
    created_at: datetime


class CallDetailResponse(CallResponse):
    agent_name: str | None = None
    contact_name: str | None = None
    transcript: CallTranscriptResponse | None = None
    analysis: CallAnalysisResponse | None = None


class CallListResponse(APIModel):
    items: list[CallDetailResponse]
    total: int
    page: int
    page_size: int


class LiveCallItem(APIModel):
    id: str
    agent_id: str
    agent_name: str | None = None
    campaign_id: str | None = None
    campaign_name: str | None = None
    contact_id: str | None = None
    contact_name: str | None = None
    direction: CallDirection
    status: CallStatus
    from_number: str
    to_number: str
    started_at: datetime | None = None
    duration_sec: int = 0


class LiveCallsResponse(APIModel):
    items: list[LiveCallItem]
    active_count: int
    max_concurrent_calls: int


class RTCTokenRequest(APIModel):
    room_id: str
    user_id: str | None = None
    agent_id: str | None = None
    provider: str | None = None  # None = use server default
    effective_time_sec: int = 3600


class RTCTokenResponse(APIModel):
    provider: str
    token: str
    room_id: str
    user_id: str
    server_url: str | None = None
    app_id: str | None = None
    expires_in_seconds: int = 3600
    extra: dict[str, Any] = Field(default_factory=dict+)
 