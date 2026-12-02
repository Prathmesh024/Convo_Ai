"""Call history, live monitoring, recordings, CSV export and outbound dialing endpoints (/api/v1/calls)."""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import RedirectResponse

from app.api.deps import CurrentUser, DbSession, RedisClient, require_permission
from app.core.exceptions import AppError
from app.models.enums import CallDirection, CallStatus, Sentiment
from app.schemas.call import (
    CallDetailResponse,
    CallListResponse,
    LiveCallsResponse,
    OutboundCallRequest,
    RTCTokenRequest,
    RTCTokenResponse,
)
from app.services.call_service import CallService
from app.services.plan_limit_service import PlanLimitService

router = APIRouter(prefix="/calls", tags=["Calls & Recordings"])

CanRead = [Depends(require_permission("calls", "read"))]
CanWrite = [Depends(require_permission("calls", "write"))]


def get_call_service(db: DbSession) -> CallService:
    return CallService(db)


Service = Annotated[CallService, Depends(get_call_service)]


@router.get("", response_model=CallListResponse, dependencies=CanRead, summary="List call records (paginated, filterable)")
async def list_calls(
    current_user: CurrentUser,
    service: Service,
    agent_id: str | None = Query(None, description="Filter by agent"),
    campaign_id: str | None = Query(None, description="Filter by campaign"),
    status_filter: CallStatus | None = Query(None, alias="status"),
    direction: CallDirection | None = Query(None, description="INBOUND or OUTBOUND"),
    sentiment: Sentiment | None = Query(None, description="POSITIVE, NEUTRAL, or NEGATIVE"),
    disposition: str | None = Query(None, description="Filter by post-call disposition"),
    date_from: datetime | None = Query(None, description="Filter calls created on or after this timestamp"),
    date_to: datetime | None = Query(None, description="Filter calls created on or before this timestamp"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> CallListResponse:
    calls, total = await service.list_calls(
        current_user.organization_id,
        agent_id=agent_id,
        campaign_id=campaign_id,
        status=status_filter,
        direction=direction,
        sentiment=sentiment,
        disposition=disposition,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )
    return CallListResponse(
        items=calls,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/live", response_model=LiveCallsResponse, dependencies=CanRead, summary="Get active live calls and concurrency usage")
async def get_live_calls(
    current_user: CurrentUser,
    service: Service,
    redis: RedisClient,
) -> LiveCallsResponse:
    return await service.get_live_calls(current_user.organization_id, redis)


@router.get("/export", dependencies=CanRead, summary="Export filtered call history as CSV")
async def export_calls_csv(
    current_user: CurrentUser,
    service: Service,
    agent_id: str | None = Query(None, description="Filter by agent"),
    campaign_id: str | None = Query(None, description="Filter by campaign"),
    status_filter: CallStatus | None = Query(None, alias="status"),
    direction: CallDirection | None = Query(None, description="INBOUND or OUTBOUND"),
    sentiment: Sentiment | None = Query(None, description="POSITIVE, NEUTRAL, or NEGATIVE"),
    disposition: str | None = Query(None, description="Filter by post-call disposition"),
    date_from: datetime | None = Query(None, description="Filter calls created on or after this timestamp"),
    date_to: datetime | None = Query(None, description="Filter calls created on or before this timestamp"),
) -> Response:
    csv_data = await service.export_calls_csv(
        current_user.organization_id,
        agent_id=agent_id,
        campaign_id=campaign_id,
        status=status_filter,
        direction=direction,
        sentiment=sentiment,
        disposition=disposition,
        date_from=date_from,
        date_to=date_to,
    )
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="calls_export.csv"'},
    )


@router.post("/outbound", response_model=CallDetailResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Trigger a single outbound call")
async def trigger_outbound_call(
    payload: OutboundCallRequest,
    current_user: CurrentUser,
    service: Service,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
) -> CallDetailResponse:
    guard = PlanLimitService(db, redis)
    # 1. Subscription status guard — CANCELLED = 403, PAST_DUE = warning header
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning
    # 2. Plan limit: max_calls_per_month
    await guard.check_monthly_calls(current_user.organization_id)
    # 3. Plan limit: max_concurrent_calls (Redis atomic counter per Section 6)
    await guard.check_concurrent_calls(current_user.organization_id)

    call = await service.initiate_outbound_call(current_user.organization_id, payload)
    request.state.audit_action = "call.outbound_trigger"
    request.state.audit_resource = ("call", call.id)
    return call


@router.get("/{call_id}", response_model=CallDetailResponse, dependencies=CanRead, summary="Get full call details, recording, and transcript")
async def get_call_detail(
    call_id: str,
    current_user: CurrentUser,
    service: Service,
) -> CallDetailResponse:
    return await service.get_call(current_user.organization_id, call_id)


@router.get("/{call_id}/recording", status_code=status.HTTP_307_TEMPORARY_REDIRECT, dependencies=CanRead, summary="Redirect to S3 signed URL for call recording")
async def get_call_recording(
    call_id: str,
    current_user: CurrentUser,
    service: Service,
) -> RedirectResponse:
    signed_url = await service.get_recording_signed_url(current_user.organization_id, call_id)
    return RedirectResponse(url=signed_url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@router.post(
    "/rtc/token",
    response_model=RTCTokenResponse,
    status_code=status.HTTP_200_OK,
    dependencies=CanWrite,
    summary="Generate a secure WebRTC voice calling token for any configured operator",
)
async def generate_rtc_token(
    payload: RTCTokenRequest,
    current_user: CurrentUser,
) -> RTCTokenResponse:
    from app.telephony.rtc_base import get_rtc_provider

    adapter = get_rtc_provider(payload.provider)
    if not adapter.is_configured():
        raise AppError(
            f"WebRTC operator {adapter.name!r} is not configured with active credentials.",
            status_code=503,
            code="RTC_OPERATOR_NOT_CONFIGURED",
        )

    user_id = payload.user_id or current_user.id
    token_data = await adapter.generate_token(
        user_id=user_id,
        room_id=payload.room_id,
        effective_time_sec=payload.effective_time_sec,
    )

    return RTCTokenResponse(
        provider=adapter.name,
        token=token_data["token"],
        room_id=payload.room_id,
        user_id=user_id,
        server_url=token_data.get("server_url"),
        app_id=str(token_data.get("app_id")) if token_data.get("app_id") is not None else None,
        expires_in_seconds=payload.effective_time_sec,
        extra=token_data.get("extra", {}),
    )
    