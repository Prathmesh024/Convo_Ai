"""Phone number schemas for tenant organization telephony management (/api/v1/phone-numbers)."""

from datetime import datetime

from pydantic import Field

from app.models.base import E164_REGEX
from app.models.enums import PhoneNumberDirection, TelephonyProviderName
from app.schemas.common import APIModel


class PhoneNumberCreateRequest(APIModel):
    """Payload to register an organization phone number."""

    number: str = Field(
        ...,
        pattern=E164_REGEX,
        description="International E.164 phone number format e.g. +919876543210",
    )
    provider: TelephonyProviderName = Field(
        ...,
        description="Telephony carrier / provider (twilio | plivo | exotel)",
    )
    provider_sid: str | None = Field(
        default=None,
        max_length=100,
        description="External carrier resource identifier if provisioned",
    )
    direction: PhoneNumberDirection = Field(
        default=PhoneNumberDirection.BOTH,
        description="Permitted traffic direction (INBOUND | OUTBOUND | BOTH)",
    )
    agent_id: str | None = Field(
        default=None,
        description="Optional ID of voice agent assigned to this number",
    )


class PhoneNumberUpdateRequest(APIModel):
    """Payload to update an organization phone number."""

    agent_id: str | None = Field(
        default=None,
        description="Agent ID to bind, or null to unbind",
    )
    direction: PhoneNumberDirection | None = Field(
        default=None,
        description="Traffic direction (INBOUND | OUTBOUND | BOTH)",
    )
    is_active: bool | None = Field(
        default=None,
        description="Enable or disable calling through this number",
    )


class PhoneNumberResponse(APIModel):
    """Phone number response representation (never exposes secrets or provider credentials)."""

    id: str
    organization_id: str
    number: str
    provider: TelephonyProviderName
    provider_sid: str | None = None
    agent_id: str | None = None
    direction: PhoneNumberDirection
    is_active: bool
    created_at: datetime
