"""Agent configuration endpoints (/api/v1/agents)."""

from typing import Annotated
from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.ai.llm_router import LLMRouter
from app.ai.registry import get_llm_router
from app.api.deps import CurrentUser, DbSession, RedisClient, require_permission
from app.models.enums import AgentStatus
from app.schemas.agent import (
    AgentCreateRequest,
    AgentListResponse,
    AgentResponse,
    AgentTestRequest,
    AgentTestResponse,
    AgentToolCreate,
    AgentToolResponse,
    AgentToolUpdate,
    AgentUpdateRequest,
)
from app.schemas.common import MessageResponse
from app.services.agent_service import AgentService
from app.services.plan_limit_service import PlanLimitService

router = APIRouter(prefix="/agents", tags=["Agents"])

CanRead = [Depends(require_permission("agents", "read"))]
CanWrite = [Depends(require_permission("agents", "write"))]
CanDelete = [Depends(require_permission("agents", "delete"))]


def get_agent_service(db: DbSession) -> AgentService:
    return AgentService(db)


Service = Annotated[AgentService, Depends(get_agent_service)]


@router.get("", response_model=AgentListResponse, dependencies=CanRead, summary="List all agents")
async def list_agents(
    current_user: CurrentUser,
    service: Service,
    status_filter: AgentStatus | None = Query(None, alias="status"),
    search: str | None = Query(None, description="Search by name"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> AgentListResponse:
    agents, total = await service.list_agents(
        current_user.organization_id,
        status=status_filter,
        search=search,
        page=page,
        page_size=page_size,
    )
    return AgentListResponse(
        items=[AgentResponse.model_validate(a) for a in agents],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("", response_model=AgentResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Create a new agent")
async def create_agent(
    payload: AgentCreateRequest,
    current_user: CurrentUser,
    service: Service,
    db: DbSession,
    redis: RedisClient,
    request: Request,
    response: Response,
) -> AgentResponse:
    guard = PlanLimitService(db, redis)
    # 1. Subscription status guard — CANCELLED = 403, PAST_DUE = warning header
    warning = await guard.check_subscription_status(current_user.organization_id)
    if warning:
        response.headers["X-Subscription-Warning"] = warning
    # 2. Plan limit: max_agents
    await guard.check_agents(current_user.organization_id)

    agent = await service.create_agent(current_user.organization_id, payload)
    request.state.audit_action = "agent.create"
    request.state.audit_resource = ("agent", agent.id)
    return AgentResponse.model_validate(agent)


@router.get("/{agent_id}", response_model=AgentResponse, dependencies=CanRead, summary="Get agent details")
async def get_agent(agent_id: str, current_user: CurrentUser, service: Service) -> AgentResponse:
    agent = await service.get_agent(current_user.organization_id, agent_id)
    return AgentResponse.model_validate(agent)


@router.put("/{agent_id}", response_model=AgentResponse, dependencies=CanWrite, summary="Update an agent")
async def update_agent(
    agent_id: str,
    payload: AgentUpdateRequest,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> AgentResponse:
    agent = await service.update_agent(current_user.organization_id, agent_id, payload)
    request.state.audit_action = "agent.update"
    request.state.audit_resource = ("agent", agent.id)
    return AgentResponse.model_validate(agent)


@router.delete("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=CanDelete, summary="Soft-delete an agent")
async def delete_agent(
    agent_id: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> Response:
    await service.delete_agent(current_user.organization_id, agent_id)
    request.state.audit_action = "agent.delete"
    request.state.audit_resource = ("agent", agent_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{agent_id}/test", response_model=AgentTestResponse, dependencies=CanRead, summary="Simulate agent conversation turn")
async def test_agent(
    agent_id: str,
    payload: AgentTestRequest,
    current_user: CurrentUser,
    service: Service,
    llm_router: Annotated[LLMRouter, Depends(get_llm_router)],
) -> AgentTestResponse:
    return await service.test_agent(
        current_user.organization_id,
        agent_id,
        payload.caller_utterance,
        payload.conversation_history,
        llm_router,
    )


# ── Tools ──────────────────────────────────────────────────────────────────


@router.get("/{agent_id}/tools", response_model=list[AgentToolResponse], dependencies=CanRead, summary="List agent tools")
async def list_tools(agent_id: str, current_user: CurrentUser, service: Service) -> list[AgentToolResponse]:
    tools = await service.list_tools(current_user.organization_id, agent_id)
    return [AgentToolResponse.model_validate(t) for t in tools]


@router.post("/{agent_id}/tools", response_model=AgentToolResponse, status_code=status.HTTP_201_CREATED, dependencies=CanWrite, summary="Add a tool to an agent")
async def add_tool(
    agent_id: str,
    payload: AgentToolCreate,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> AgentToolResponse:
    tool = await service.add_tool(current_user.organization_id, agent_id, payload)
    request.state.audit_action = "agent_tool.create"
    request.state.audit_resource = ("agent_tool", tool.id)
    return AgentToolResponse.model_validate(tool)


@router.put("/{agent_id}/tools/{tool_id}", response_model=AgentToolResponse, dependencies=CanWrite, summary="Update an agent tool")
async def update_tool(
    agent_id: str,
    tool_id: str,
    payload: AgentToolUpdate,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> AgentToolResponse:
    tool = await service.update_tool(current_user.organization_id, agent_id, tool_id, payload)
    request.state.audit_action = "agent_tool.update"
    request.state.audit_resource = ("agent_tool", tool.id)
    return AgentToolResponse.model_validate(tool)


@router.delete("/{agent_id}/tools/{tool_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=CanWrite, summary="Delete an agent tool")
async def delete_tool(
    agent_id: str,
    tool_id: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> Response:
    await service.delete_tool(current_user.organization_id, agent_id, tool_id)
    request.state.audit_action = "agent_tool.delete"
    request.state.audit_resource = ("agent_tool", tool_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ── Knowledge Base Attachment ──────────────────────────────────────────────


@router.post("/{agent_id}/knowledge-bases/{kb_id}", response_model=MessageResponse, dependencies=CanWrite, summary="Attach Knowledge Base to Agent")
async def attach_knowledge_base(
    agent_id: str,
    kb_id: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> MessageResponse:
    await service.attach_knowledge_base(current_user.organization_id, agent_id, kb_id)
    request.state.audit_action = "agent.attach_kb"
    request.state.audit_resource = ("agent", agent_id)
    return MessageResponse(message="Knowledge Base successfully attached to agent")


@router.delete("/{agent_id}/knowledge-bases/{kb_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=CanWrite, summary="Detach Knowledge Base from Agent")
async def detach_knowledge_base(
    agent_id: str,
    kb_id: str,
    current_user: CurrentUser,
    service: Service,
    request: Request,
) -> Response:
    await service.detach_knowledge_base(current_user.organization_id, agent_id, kb_id)
    request.state.audit_action = "agent.detach_kb"
    request.state.audit_resource = ("agent", agent_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
