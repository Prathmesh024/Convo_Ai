"""API Key management endpoints (/api/v1/api-keys)."""

import secrets
from datetime import timedelta
from typing import Annotated
from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession, RedisClient, require_permission
from app.core.exceptions import NotFoundError
from app.core.ids import new_id
from app.core.security import hash_password
from app.core.time import utcnow
from app.models import ApiKey
from app.schemas.api_key import ApiKeyCreatedResponse, ApiKeyCreateRequest, ApiKeyResponse
from app.services.plan_limit_service import PlanLimitService

router = APIRouter(prefix="/api-keys", tags=["API Keys"])

CanRead = [Depends(require_permission("api_keys", "read"))]
CanWrite = [Depends(require_permission("api_keys", "write"))]


@router.get("", response_model=list[ApiKeyResponse], dependencies=CanRead, summary="List organization API keys")
async def list_api_keys(current_user: CurrentUser, db: DbSession) -> list[ApiKeyResponse]:
    stmt = (
        select(ApiKey)
        .where(ApiKey.organization_id == current_user.organization_id)
        .order_by(ApiKey.created_at.desc())
    )
    keys = (await db.execute(stmt)).scalars().all()
    return [ApiKeyResponse.model_validate(k) for k in keys]


@router.post("", response_model=ApiKeyCreatedResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Generate a new API key")
async def generate_api_key(
    payload: ApiKeyCreateRequest,
    current_user: CurrentUser,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
) -> ApiKeyCreatedResponse:
    guard = PlanLimitService(db, redis)
    # 1. Subscription + trial expiry guard
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning
    # 2. Feature entitlement: api_access must be enabled (Starter/Trial plan has api_access=false)
    await guard.check_feature(current_user.organization_id, "api_access", "API Access")

    # Format: vocai_live_<28 hex chars>
    raw_secret = f"vocai_live_{secrets.token_hex(20)}"
    prefix = raw_secret[:8]
    hashed = hash_password(raw_secret)

    now = utcnow()
    expires_at = now + timedelta(days=payload.expires_in_days) if payload.expires_in_days else None

    api_key = ApiKey(
        id=new_id(),
        organization_id=current_user.organization_id,
        name=payload.name,
        key_prefix=prefix,
        key_hash=hashed,
        scopes=payload.scopes,
        expires_at=expires_at,
        is_active=True,
    )
    db.add(api_key)
    await db.commit()

    request.state.audit_action = "api_key.create"
    request.state.audit_resource = ("api_key", api_key.id)

    return ApiKeyCreatedResponse(
        id=api_key.id,
        name=api_key.name,
        key_prefix=prefix,
        secret_key=raw_secret,
        scopes=api_key.scopes,
        expires_at=expires_at,
        created_at=now,
    )


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=CanWrite, summary="Revoke an API key")
async def revoke_api_key(
    key_id: str,
    current_user: CurrentUser,
    db: DbSession,
    request: Request,
) -> Response:
    stmt = select(ApiKey).where(ApiKey.id == key_id, ApiKey.organization_id == current_user.organization_id)
    key = (await db.execute(stmt)).scalar_one_or_none()
    if not key:
        raise NotFoundError("API Key not found")

    await db.delete(key)
    await db.commit()

    request.state.audit_action = "api_key.delete"
    request.state.audit_resource = ("api_key", key_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
