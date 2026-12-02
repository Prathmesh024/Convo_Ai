"""Pydantic schemas for Agent and Agent Tool management."""

from datetime import datetime
from typing import Any
from pydantic import Field

from app.models.enums import AgentStatus, HttpMethod, VoiceProvider
from app.schemas.common import APIModel


class AgentToolCreate(APIModel):
    name: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]{1,64}$", description="Function name for LLM")
    description: str = Field(..., min_length=1, description="What the tool does and when the LLM should call it")
    method: HttpMethod = HttpMethod.POST
    endpoint_url: str = Field(..., description="Target HTTPS/HTTP URL for tool execution")
    headers: dict[str, Any] | None = None
    auth_value: str | None = Field(None, description="API key or Bearer token (stored encrypted with Fernet)")
    params_schema: dict[str, Any] = Field(default_factory=dict, description="JSON schema describing tool arguments")
    is_active: bool = True


class AgentToolUpdate(APIModel):
    name: str | None = Field(None, min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    description: str | None = None
    method: HttpMethod | None = None
    endpoint_url: str | None = None
    headers: dict[str, Any] | None = None
    auth_value: str | None = None
    params_schema: dict[str, Any] | None = None
    is_active: bool | None = None


class AgentToolResponse(APIModel):
    id: str
    agent_id: str
    name: str
    description: str
    method: HttpMethod
    endpoint_url: str
    headers: dict[str, Any] | None = None
    params_schema: dict[str, Any]
    is_active: bool
    created_at: datetime


class AgentCreateRequest(APIModel):
    name: str = Field(..., min_length=2, max_length=255)
    description: str | None = None
    purpose: str | None = Field(None, max_length=500)
    status: AgentStatus = AgentStatus.DRAFT
    system_prompt: str = Field(..., description="Core persona, guidelines, and conversation flow")
    greeting: str | None = Field(None, description="First sentence spoken when the call is answered")
    personality: str | None = Field(None, max_length=100)
    tone: str | None = Field("professional", max_length=100)
    objectives: list[Any] | None = Field(default_factory=list, description="Target outcomes or disposition categories")
    escalation_rules: dict[str, Any] | None = None

    # Voice configuration
    voice_provider: VoiceProvider = VoiceProvider.GROQ
    voice_id: str = "tara"
    language: str = "en-IN"
    speaking_speed: float = Field(1.0, gt=0, le=4.0)

    # Calling behaviour
    max_call_duration_sec: int = Field(600, gt=0)
    silence_timeout_sec: int = Field(8, gt=0)
    human_handoff_enabled: bool = False
    handoff_number: str | None = Field(None, pattern=r"^\+[1-9][0-9]{7,14}$")
    business_hours: dict[str, Any] | None = None

    # Per-agent LLM overrides
    llm_config: dict[str, Any] = Field(
        default_factory=lambda: {"temperature": 0.7, "max_tokens": 150, "model": "openai/gpt-oss-120b"}
    )
    call_recording_enabled: bool = True


class AgentUpdateRequest(APIModel):
    name: str | None = Field(None, min_length=2, max_length=255)
    description: str | None = None
    purpose: str | None = None
    status: AgentStatus | None = None
    system_prompt: str | None = None
    greeting: str | None = None
    personality: str | None = None
    tone: str | None = None
    objectives: list[Any] | None = None
    escalation_rules: dict[str, Any] | None = None

    voice_provider: VoiceProvider | None = None
    voice_id: str | None = None
    language: str | None = None
    speaking_speed: float | None = Field(None, gt=0, le=4.0)

    max_call_duration_sec: int | None = Field(None, gt=0)
    silence_timeout_sec: int | None = Field(None, gt=0)
    human_handoff_enabled: bool | None = None
    handoff_number: str | None = Field(None, pattern=r"^\+[1-9][0-9]{7,14}$")
    business_hours: dict[str, Any] | None = None

    llm_config: dict[str, Any] | None = None
    call_recording_enabled: bool | None = None


class KnowledgeBaseBrief(APIModel):
    id: str
    name: str
    description: str | None = None


class AgentResponse(APIModel):
    id: str
    organization_id: str
    name: str
    description: str | None
    purpose: str | None
    status: AgentStatus
    system_prompt: str
    greeting: str | None
    personality: str | None
    tone: str | None
    objectives: list[Any] | None
    escalation_rules: dict[str, Any] | None
    voice_provider: VoiceProvider
    voice_id: str
    language: str
    speaking_speed: float
    max_call_duration_sec: int
    silence_timeout_sec: int
    human_handoff_enabled: bool
    handoff_number: str | None
    business_hours: dict[str, Any] | None
    llm_config: dict[str, Any]
    call_recording_enabled: bool
    created_at: datetime
    updated_at: datetime
    tools: list[AgentToolResponse] = []
    knowledge_bases: list[KnowledgeBaseBrief] = []


class AgentListResponse(APIModel):
    items: list[AgentResponse]
    total: int
    page: int
    page_size: int


class AgentTestRequest(APIModel):
    caller_utterance: str = Field(..., min_length=1, description="Simulated caller speech")
    conversation_history: list[dict[str, str]] = Field(default_factory=list, description="Past turns: [{'role': 'user'|'assistant', 'content': '...'}]")


class AgentTestResponse(APIModel):
    agent_response: str
    model: str
    provider: str
    latency_ms: float
    knowledge_context_used: list[str] = []
