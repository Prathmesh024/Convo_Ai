"""Pydantic schemas for Dashboard and Analytics metrics."""

from pydantic import Field
from app.schemas.call import CallResponse
from app.schemas.common import APIModel


class DashboardOverviewResponse(APIModel):
    total_calls_today: int = 0
    total_minutes_today: float = 0.0
    active_agents: int = 0
    running_campaigns: int = 0
    call_success_rate: float = 0.0
    sentiment_breakdown: dict[str, int] = Field(
        default_factory=lambda: {"POSITIVE": 0, "NEUTRAL": 0, "NEGATIVE": 0}
    )
    recent_calls: list[CallResponse] = []


class CallVolumePoint(APIModel):
    date: str
    inbound_calls: int = 0
    outbound_calls: int = 0
    total_duration_minutes: float = 0.0


class CallVolumeResponse(APIModel):
    points: list[CallVolumePoint]


class DispositionCount(APIModel):
    disposition: str
    count: int = 0
    percentage: float = 0.0


class SentimentAndDispositionResponse(APIModel):
    total_analyzed: int = 0
    sentiment_breakdown: dict[str, int] = Field(
        default_factory=lambda: {"POSITIVE": 0, "NEUTRAL": 0, "NEGATIVE": 0}
    )
    disposition_breakdown: list[DispositionCount] = []


class AgentPerformanceItem(APIModel):
    agent_id: str
    agent_name: str
    purpose: str | None = None
    status: str
    total_calls: int = 0
    connected_calls: int = 0
    completed_calls: int = 0
    connect_rate: float = 0.0
    success_rate: float = 0.0
    avg_duration_sec: float = 0.0
    positive_sentiment_rate: float = 0.0


class AgentAnalyticsResponse(APIModel):
    items: list[AgentPerformanceItem]

