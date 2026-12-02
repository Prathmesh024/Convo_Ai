"""Platform (Super Admin) shared schemas and pagination envelopes."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Generic, TypeVar

from pydantic import Field

from app.models.enums import (
    BillingCycle,
    OrganizationStatus,
    PaymentGateway,
    SubscriptionStatus,
)
from app.schemas.common import APIModel

T = TypeVar("T")


class PlatformPage(APIModel, Generic[T]):
    """Pagination envelope for Super Admin panel list routes."""

    items: list[T]
    total: int
    limit: int
    offset: int


# ── Organization Schemas ──────────────────────────────────────────────────────


class OrganizationSuspendRequest(APIModel):
    """Payload to suspend an organization."""

    reason: str = Field(..., min_length=1, max_length=500, description="Reason for suspension")


class SubscriptionSummary(APIModel):
    """Subscription info embedded in organization detail."""

    id: str
    plan_id: str
    plan_name: str | None = None
    status: SubscriptionStatus
    billing_cycle: BillingCycle
    current_period_start: datetime
    current_period_end: datetime
    payment_gateway: PaymentGateway | None = None
    admin_notes: str | None = None


class UsageSummary(APIModel):
    """Monthly usage record embedded in organization detail."""

    period_month: str
    total_calls: int = 0
    total_minutes: float = 0.0
    groq_llm_tokens: int = 0
    groq_stt_seconds: float = 0.0
    groq_tts_chars: int = 0
    groq_cost_usd: Decimal = Decimal("0")


class OrganizationListItem(APIModel):
    """Compact organization summary for paginated list."""

    id: str
    name: str
    slug: str
    logo_url: str | None = None
    timezone: str
    status: OrganizationStatus
    created_at: datetime
    plan_id: str | None = None
    plan_name: str | None = None
    subscription_status: SubscriptionStatus | None = None


class OrganizationDetail(APIModel):
    """Detailed organization view with subscription and usage summary."""

    id: str
    name: str
    slug: str
    logo_url: str | None = None
    timezone: str
    status: OrganizationStatus
    created_at: datetime
    updated_at: datetime
    subscription: SubscriptionSummary | None = None
    usage_summary: UsageSummary | None = None


# ── Audit Log Schemas ────────────────────────────────────────────────────────


class PlatformAuditLogItem(APIModel):
    """Single platform audit log event representation."""

    id: str
    platform_user_id: str
    actor_email: str | None = None
    actor_name: str | None = None
    action: str
    target_org_id: str | None = None
    details: dict[str, Any] | None = None
    ip_address: str | None = None
    created_at: datetime

