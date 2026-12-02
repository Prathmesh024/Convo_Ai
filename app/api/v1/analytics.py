"""Analytics and Dashboard reporting endpoints (/api/v1/analytics)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import CurrentUser, DbSession, require_permission
from app.schemas.analytics import (
    AgentAnalyticsResponse,
    CallVolumeResponse,
    DashboardOverviewResponse,
    SentimentAndDispositionResponse,
)
from app.services.call_service import CallService

router = APIRouter(prefix="/analytics", tags=["Analytics & KPIs"])

CanRead = [Depends(require_permission("analytics", "read"))]


def get_call_service(db: DbSession) -> CallService:
    return CallService(db)


Service = Annotated[CallService, Depends(get_call_service)]


@router.get("/overview", response_model=DashboardOverviewResponse, dependencies=CanRead, summary="Real-time dashboard KPIs and overview metrics")
async def get_dashboard_overview(current_user: CurrentUser, service: Service) -> DashboardOverviewResponse:
    return await service.get_dashboard_overview(current_user.organization_id)


@router.get("/calls", response_model=CallVolumeResponse, dependencies=CanRead, summary="Call volume and duration chart points")
@router.get("/volume", response_model=CallVolumeResponse, dependencies=CanRead, summary="Call volume and duration chart points (alias)")
async def get_call_volume_chart(
    current_user: CurrentUser,
    service: Service,
    days: int = Query(7, ge=1, le=90, description="Number of past days to plot"),
) -> CallVolumeResponse:
    return await service.get_call_volume_chart(current_user.organization_id, days=days)


@router.get("/sentiment", response_model=SentimentAndDispositionResponse, dependencies=CanRead, summary="Sentiment and disposition breakdown")
async def get_sentiment_breakdown(
    current_user: CurrentUser,
    service: Service,
    days: int = Query(30, ge=1, le=365, description="Lookback window in days"),
) -> SentimentAndDispositionResponse:
    return await service.get_sentiment_and_disposition(current_user.organization_id, days=days)


@router.get("/agents", response_model=AgentAnalyticsResponse, dependencies=CanRead, summary="Per-agent performance leaderboard")
async def get_agent_performance(
    current_user: CurrentUser,
    service: Service,
    days: int = Query(30, ge=1, le=365, description="Lookback window in days"),
) -> AgentAnalyticsResponse:
    return await service.get_agent_analytics(current_user.organization_id, days=days)
