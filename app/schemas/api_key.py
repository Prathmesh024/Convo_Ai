"""Pydantic schemas for API Keys."""

from datetime import datetime
from pydantic import Field

from app.schemas.common import APIModel


class ApiKeyCreateRequest(APIModel):
    name: str = Field(..., min_length=2, max_length=255)
    scopes: dict[str, list[str]] = Field(
        default_factory=lambda: {"calls": ["read", "write"], "contacts": ["read", "write"]}
    )
    expires_in_days: int | None = Field(None, ge=1, le=365)


class ApiKeyCreatedResponse(APIModel):
    id: str
    name: str
    key_prefix: str
    secret_key: str = Field(..., description="Full secret key. Shown ONCE upon generation.")
    scopes: dict[str, list[str]]
    expires_at: datetime | None = None
    created_at: datetime


class ApiKeyResponse(APIModel):
    id: str
    name: str
    key_prefix: str
    scopes: dict[str, list[str]]
    last_used_at: datetime | None = None
    expires_at: datetime | None = None
    is_active: bool
    created_at: datetime
