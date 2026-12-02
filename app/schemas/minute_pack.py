"""Pydantic schemas for Minute Packs, Transactions, Minute Grants, and Minute Ledger."""

from datetime import datetime
from typing import Any, Literal
from pydantic import Field, field_validator

from app.models.enums import (
    MinuteGrantSource,
    MinuteGrantStatus,
    MinuteLedgerEntryType,
    MinutePackTransactionStatus,
)
from app.schemas.common import APIModel

ALLOWED_CURRENCIES = {"INR"}


class MinutePackCreate(APIModel):
    name: str = Field(..., min_length=1, max_length=80, description="Pack name (1..80 chars)")
    description: str | None = Field(default=None, description="Optional customer-facing description")
    minutes: int = Field(..., ge=1, le=100000, description="Calling minutes in pack (1..100000)")
    price_paise: int = Field(..., ge=0, description="Price in paise (>= 0, e.g. 99900 = INR 999.00)")
    currency: str = Field(default="INR", description="Currency code (currently INR only)")
    validity_days: int | None = Field(default=None, ge=1, le=365, description="Validity period in days (1..365 or null)")
    is_active: bool = Field(default=True, description="Whether pack is active for purchase")
    sort_order: int = Field(default=0, description="Display order for UI listings")

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        if v.upper() not in ALLOWED_CURRENCIES:
            raise ValueError(f"Currency '{v}' is not supported. Allowed: {sorted(ALLOWED_CURRENCIES)}")
        return v.upper()


class MinutePackUpdate(APIModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    description: str | None = None
    minutes: int | None = Field(default=None, ge=1, le=100000)
    price_paise: int | None = Field(default=None, ge=0)
    currency: str | None = None
    validity_days: int | None = Field(default=None, ge=1, le=365)
    is_active: bool | None = None
    sort_order: int | None = None

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str | None) -> str | None:
        if v is not None and v.upper() not in ALLOWED_CURRENCIES:
            raise ValueError(f"Currency '{v}' is not supported. Allowed: {sorted(ALLOWED_CURRENCIES)}")
        return v.upper() if v else None


class MinutePackResponse(APIModel):
    id: str
    name: str
    description: str | None
    minutes: int
    price_paise: int
    currency: str
    validity_days: int | None
    is_active: bool
    sort_order: int
    created_by_platform_user_id: str | None
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None


class TenantMinutePackResponse(APIModel):
    """Public, tenant-facing view of an add-on pack. Never exposes admin metadata or created_by."""

    id: str
    name: str
    description: str | None
    minutes: int
    price_paise: int
    currency: str
    validity_days: int | None


class MinutePackPurchaseRequest(APIModel):
    """Payload to initiate a minute pack purchase."""

    minute_pack_id: str
    # Note: Any amount, minutes, or pricing sent in body is strictly ignored by the server.


class MinutePackPurchaseResponse(APIModel):
    """Checkout response containing Razorpay order credentials for client payment."""

    order_id: str
    amount_paise: int
    currency: str
    key_id: str | None
    transaction_id: str


class MinutePackTransactionCreate(APIModel):
    minute_pack_id: str
    idempotency_key: str = Field(..., max_length=100)
    provider: str = Field(default="razorpay", max_length=20)


class MinutePackTransactionResponse(APIModel):
    id: str
    organization_id: str
    minute_pack_id: str
    provider: str
    provider_order_id: str | None = None
    provider_payment_id: str | None = None
    amount_paise: int
    currency: str
    minutes_snapshot: int
    validity_days_snapshot: int | None = None
    pack_name_snapshot: str
    status: MinutePackTransactionStatus
    idempotency_key: str
    failure_reason: str | None = None
    created_at: datetime
    paid_at: datetime | None = None


class MinuteGrantAdminCreate(APIModel):
    organization_id: str
    source: MinuteGrantSource = MinuteGrantSource.ADMIN_GRANT
    seconds_granted: int = Field(..., gt=0, description="Seconds granted to organization")
    validity_days: int | None = Field(default=None, gt=0, description="Validity period in days")


class MinuteGrantResponse(APIModel):
    id: str
    organization_id: str
    source: MinuteGrantSource
    minute_pack_id: str | None
    minute_pack_transaction_id: str | None
    seconds_granted: int
    seconds_used: int
    expires_at: datetime | None
    status: MinuteGrantStatus
    created_at: datetime


class MinuteLedgerResponse(APIModel):
    id: str
    organization_id: str
    call_id: str | None
    minute_grant_id: str | None
    entry_type: MinuteLedgerEntryType
    seconds_delta: int
    balance_after_seconds: int
    created_at: datetime
