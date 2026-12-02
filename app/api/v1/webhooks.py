"""Webhook endpoints and delivery logs (/api/v1/webhooks)."""

import secrets
from typing import Annotated
from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy import select

from app.api.deps import CurrentUser, DbSession, RedisClient, require_permission
from app.core.exceptions import NotFoundError
from app.core.ids import new_id
from app.core.security import encrypt_secret
from app.models import WebhookDelivery, WebhookEndpoint
from app.schemas.webhook import (
    WebhookDeliveryResponse,
    WebhookEndpointCreate,
    WebhookEndpointResponse,
    WebhookEndpointUpdate,
)
from app.services.plan_limit_service import PlanLimitService

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])

CanRead = [Depends(require_permission("webhooks", "read"))]
CanWrite = [Depends(require_permission("webhooks", "write"))]


@router.get("", response_model=list[WebhookEndpointResponse], dependencies=CanRead, summary="List organization webhook endpoints")
async def list_webhook_endpoints(current_user: CurrentUser, db: DbSession) -> list[WebhookEndpointResponse]:
    stmt = (
        select(WebhookEndpoint)
        .where(WebhookEndpoint.organization_id == current_user.organization_id)
        .order_by(WebhookEndpoint.created_at.desc())
    )
    endpoints = (await db.execute(stmt)).scalars().all()
    return [WebhookEndpointResponse.model_validate(ep) for ep in endpoints]


@router.post("", response_model=WebhookEndpointResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Register a webhook endpoint")
async def register_webhook_endpoint(
    payload: WebhookEndpointCreate,
    current_user: CurrentUser,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
) -> WebhookEndpointResponse:
    guard = PlanLimitService(db, redis)
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning
    await guard.check_feature(current_user.organization_id, "webhooks", "Webhooks")

    signing_secret = secrets.token_hex(24)
    endpoint = WebhookEndpoint(
        id=new_id(),
        organization_id=current_user.organization_id,
        url=payload.url,
        events=payload.events,
        secret_encrypted=encrypt_secret(signing_secret),
        is_active=True,
    )
    db.add(endpoint)
    await db.commit()
    await db.refresh(endpoint)

    request.state.audit_action = "webhook.create"
    request.state.audit_resource = ("webhook", endpoint.id)
    return WebhookEndpointResponse.model_validate(endpoint)


@router.put("/{endpoint_id}", response_model=WebhookEndpointResponse, dependencies=CanWrite, summary="Update a webhook endpoint")
async def update_webhook_endpoint(
    endpoint_id: str,
    payload: WebhookEndpointUpdate,
    current_user: CurrentUser,
    db: DbSession,
    request: Request,
) -> WebhookEndpointResponse:
    stmt = select(WebhookEndpoint).where(
        WebhookEndpoint.id == endpoint_id, WebhookEndpoint.organization_id == current_user.organization_id
    )
    endpoint = (await db.execute(stmt)).scalar_one_or_none()
    if not endpoint:
        raise NotFoundError("Webhook endpoint not found")

    if payload.url is not None:
        endpoint.url = payload.url
    if payload.events is not None:
        endpoint.events = payload.events
    if payload.is_active is not None:
        endpoint.is_active = payload.is_active

    await db.commit()
    await db.refresh(endpoint)

    request.state.audit_action = "webhook.update"
    request.state.audit_resource = ("webhook", endpoint_id)
    return WebhookEndpointResponse.model_validate(endpoint)


@router.delete("/{endpoint_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=CanWrite, summary="Delete a webhook endpoint")
async def delete_webhook_endpoint(
    endpoint_id: str,
    current_user: CurrentUser,
    db: DbSession,
    request: Request,
) -> Response:
    stmt = select(WebhookEndpoint).where(
        WebhookEndpoint.id == endpoint_id, WebhookEndpoint.organization_id == current_user.organization_id
    )
    endpoint = (await db.execute(stmt)).scalar_one_or_none()
    if not endpoint:
        raise NotFoundError("Webhook endpoint not found")

    await db.delete(endpoint)
    await db.commit()

    request.state.audit_action = "webhook.delete"
    request.state.audit_resource = ("webhook", endpoint_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{endpoint_id}/deliveries", response_model=list[WebhookDeliveryResponse], dependencies=CanRead, summary="List recent webhook deliveries")
async def list_webhook_deliveries(
    endpoint_id: str,
    current_user: CurrentUser,
    db: DbSession,
) -> list[WebhookDeliveryResponse]:
    # Ensure endpoint belongs to org
    stmt_ep = select(WebhookEndpoint.id).where(
        WebhookEndpoint.id == endpoint_id, WebhookEndpoint.organization_id == current_user.organization_id
    )
    if not (await db.execute(stmt_ep)).scalar_one_or_none():
        raise NotFoundError("Webhook endpoint not found")

    stmt = (
        select(WebhookDelivery)
        .where(WebhookDelivery.webhook_endpoint_id == endpoint_id)
        .order_by(WebhookDelivery.created_at.desc())
        .limit(50)
    )
    deliveries = (await db.execute(stmt)).scalars().all()
    return [WebhookDeliveryResponse.model_validate(d) for d in deliveries]
