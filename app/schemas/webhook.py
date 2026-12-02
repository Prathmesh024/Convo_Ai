"""Pydantic schemas for Webhook Endpoints and Deliveries."""

from datetime import datetime
from pydantic import Field

from app.models.enums import WebhookDeliveryStatus
from app.schemas.common import APIModel


class WebhookEndpointCreate(APIModel):
    url: str = Field(..., pattern=r"^https://", description="Secure HTTPS webhook receiver URL")
    events: list[str] = Field(
        default_factory=lambda: ["call.completed", "call.failed", "campaign.completed"],
        description="Event types to subscribe to",
    )


class WebhookEndpointUpdate(APIModel):
    url: str | None = Field(None, pattern=r"^https://")
    events: list[str] | None = None
    is_active: bool | None = None


class WebhookEndpointResponse(APIModel):
    id: str
    organization_id: str
    url: str
    events: list[str]
    is_active: bool
    created_at: datetime


class WebhookDeliveryResponse(APIModel):
    id: str
    webhook_endpoint_id: str
    event_type: str
    status: WebhookDeliveryStatus
    attempt_count: int
    last_response_code: int | None = None
    next_retry_at: datetime | None = None
    created_at: datetime
