"""Campaigns management and execution endpoints (/api/v1/campaigns)."""

from typing import Annotated
from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.api.deps import CurrentUser, DbSession, RedisClient, require_permission
from app.models.enums import CampaignContactStatus, CampaignStatus
from app.schemas.campaign import (
    CampaignContactResponse,
    CampaignCreateRequest,
    CampaignListResponse,
    CampaignProgressResponse,
    CampaignResponse,
    CampaignUpdateRequest,
    EnrollContactsRequest,
    EnrollContactsResponse,
)
from app.services.campaign_service import CampaignService
from app.services.plan_limit_service import PlanLimitService

router = APIRouter(prefix="/campaigns", tags=["Campaigns"])

CanRead = [Depends(require_permission("campaigns", "read"))]
CanWrite = [Depends(require_permission("campaigns", "write"))]
CanDelete = [Depends(require_permission("campaigns", "delete"))]


def get_campaign_service(db: DbSession) -> CampaignService:
    return CampaignService(db)


Service = Annotated[CampaignService, Depends(get_campaign_service)]


@router.get("", response_model=CampaignListResponse, dependencies=CanRead, summary="List all campaigns")
async def list_campaigns(
    current_user: CurrentUser,
    service: Service,
    status_filter: CampaignStatus | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> CampaignListResponse:
    campaigns, total = await service.list_campaigns(
        current_user.organization_id, status=status_filter, page=page, page_size=page_size
    )
    return CampaignListResponse(
        items=[CampaignResponse.model_validate(c) for c in campaigns],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=CampaignResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Create a new campaign")
async def create_campaign(
    payload: CampaignCreateRequest,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> CampaignResponse:
    campaign = await service.create_campaign(current_user.organization_id, payload)
    request.state.audit_action = "campaign.create"
    request.state.audit_resource = ("campaign", campaign.id)
    return CampaignResponse.model_validate(campaign)


@router.get("/{campaign_id}", response_model=CampaignResponse, dependencies=CanRead, summary="Get campaign details")
async def get_campaign(campaign_id: str, current_user: CurrentUser, service: Service) -> CampaignResponse:
    campaign = await service.get_campaign(current_user.organization_id, campaign_id)
    return CampaignResponse.model_validate(campaign)


@router.put("/{campaign_id}", response_model=CampaignResponse, dependencies=CanWrite, summary="Update campaign configuration")
async def update_campaign(
    campaign_id: str,
    payload: CampaignUpdateRequest,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> CampaignResponse:
    campaign = await service.update_campaign(current_user.organization_id, campaign_id, payload)
    request.state.audit_action = "campaign.update"
    request.state.audit_resource = ("campaign", campaign.id)
    return CampaignResponse.model_validate(campaign)


@router.delete("/{campaign_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=CanDelete, summary="Delete a campaign")
async def delete_campaign(
    campaign_id: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> Response:
    await service.delete_campaign(current_user.organization_id, campaign_id)
    request.state.audit_action = "campaign.delete"
    request.state.audit_resource = ("campaign", campaign_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── Contacts Enrollment ────────────────────────────────────────────────────


@router.post("/{campaign_id}/enroll", response_model=EnrollContactsResponse, dependencies=CanWrite, summary="Enroll contacts by ID or Tag")
@router.post("/{campaign_id}/contacts", response_model=EnrollContactsResponse, dependencies=CanWrite, summary="Bulk add contacts to campaign")
async def enroll_contacts(
    campaign_id: str,
    payload: EnrollContactsRequest,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> EnrollContactsResponse:
    res = await service.enroll_contacts(current_user.organization_id, campaign_id, payload)
    request.state.audit_action = "campaign.enroll"
    request.state.audit_resource = ("campaign", campaign_id)
    return res


# ── Lifecycle Control ──────────────────────────────────────────────────────


@router.post("/{campaign_id}/start", response_model=CampaignResponse, dependencies=CanWrite, summary="Start or resume campaign dialing")
async def start_campaign(
    campaign_id: str,
    current_user: CurrentUser,
    service: Service,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
) -> CampaignResponse:
    guard = PlanLimitService(db, redis)
    # 1. Subscription status guard — CANCELLED = 403, PAST_DUE = warning header
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning
    # 2. Plan limit: max_calls_per_month (campaigns fire many calls)
    await guard.check_monthly_calls(current_user.organization_id)
    # 3. Plan limit: max_concurrent_calls — reserve 1 slot to confirm dialing is allowed
    #    The actual per-call slot management happens in the Celery dialer task.
    await guard.check_concurrent_calls(current_user.organization_id)
    # Release the single probe slot immediately — dialer manages its own slots
    await PlanLimitService.release_call_slot(redis, current_user.organization_id)

    campaign = await service.start_campaign(current_user.organization_id, campaign_id)
    request.state.audit_action = "campaign.start"
    request.state.audit_resource = ("campaign", campaign.id)
    return CampaignResponse.model_validate(campaign)


@router.post("/{campaign_id}/pause", response_model=CampaignResponse, dependencies=CanWrite, summary="Pause a running campaign")
async def pause_campaign(
    campaign_id: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> CampaignResponse:
    campaign = await service.pause_campaign(current_user.organization_id, campaign_id)
    request.state.audit_action = "campaign.pause"
    request.state.audit_resource = ("campaign", campaign.id)
    return CampaignResponse.model_validate(campaign)


@router.post("/{campaign_id}/stop", response_model=CampaignResponse, dependencies=CanWrite, summary="Permanently stop/cancel a campaign")
async def stop_campaign(
    campaign_id: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> CampaignResponse:
    campaign = await service.stop_campaign(current_user.organization_id, campaign_id)
    request.state.audit_action = "campaign.stop"
    request.state.audit_resource = ("campaign", campaign.id)
    return CampaignResponse.model_validate(campaign)


# ── Progress & Contacts List ───────────────────────────────────────────────


@router.get("/{campaign_id}/progress", response_model=CampaignProgressResponse, dependencies=CanRead, summary="Real-time campaign progress overview")
async def get_campaign_progress(
    campaign_id: str,
    current_user: CurrentUser,
    service: Service,
) -> CampaignProgressResponse:
    return await service.get_progress(current_user.organization_id, campaign_id)


@router.get("/{campaign_id}/contacts", response_model=list[CampaignContactResponse], dependencies=CanRead, summary="List enrolled campaign contacts")
async def list_campaign_contacts(
    campaign_id: str,
    current_user: CurrentUser,
    service: Service,
    status_filter: CampaignContactStatus | None = Query(None, alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
) -> list[CampaignContactResponse]:
    contacts, _ = await service.list_campaign_contacts(
        current_user.organization_id, campaign_id, status=status_filter, page=page, page_size=page_size
    )
    return contacts
