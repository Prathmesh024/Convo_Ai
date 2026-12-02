"""Service layer for Agent, Agent Tools, and Knowledge Base attachments."""

import time
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.ai.llm_router import LLMRouter
from app.ai.types import ChatMessage
from app.core.exceptions import ConflictError, NotFoundError
from app.core.ids import new_id
from app.core.security import encrypt_secret
from app.core.time import utcnow
from app.models import Agent, AgentTool, KnowledgeBase
from app.models.agent_knowledge_base import agent_knowledge_bases
from app.models.enums import AgentStatus
from app.schemas.agent import (
    AgentCreateRequest,
    AgentTestResponse,
    AgentToolCreate,
    AgentToolUpdate,
    AgentUpdateRequest,
)
from app.services.rag_service import retrieve_context


class AgentService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def list_agents(
        self,
        organization_id: str,
        *,
        status: AgentStatus | None = None,
        search: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Agent], int]:
        base_where = [Agent.organization_id == organization_id, Agent.deleted_at.is_(None)]
        if status:
            base_where.append(Agent.status == status)
        if search:
            base_where.append(Agent.name.ilike(f"%{search}%"))

        count_stmt = select(func.count(Agent.id)).where(*base_where)
        total = (await self.db.execute(count_stmt)).scalar_one()

        stmt = (
            select(Agent)
            .options(selectinload(Agent.tools), selectinload(Agent.knowledge_bases))
            .where(*base_where)
            .order_by(Agent.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all()), total

    async def get_agent(self, organization_id: str, agent_id: str) -> Agent:
        stmt = (
            select(Agent)
            .options(selectinload(Agent.tools), selectinload(Agent.knowledge_bases))
            .where(
                Agent.id == agent_id,
                Agent.organization_id == organization_id,
                Agent.deleted_at.is_(None),
            )
        )
        agent = (await self.db.execute(stmt)).scalar_one_or_none()
        if not agent:
            raise NotFoundError("Agent not found", code="AGENT_NOT_FOUND")
        return agent

    async def create_agent(self, organization_id: str, data: AgentCreateRequest) -> Agent:
        agent = Agent(
            id=new_id(),
            organization_id=organization_id,
            name=data.name,
            description=data.description,
            purpose=data.purpose,
            status=data.status,
            system_prompt=data.system_prompt,
            greeting=data.greeting,
            personality=data.personality,
            tone=data.tone,
            objectives=data.objectives,
            escalation_rules=data.escalation_rules,
            voice_provider=data.voice_provider,
            voice_id=data.voice_id,
            language=data.language,
            speaking_speed=data.speaking_speed,
            max_call_duration_sec=data.max_call_duration_sec,
            silence_timeout_sec=data.silence_timeout_sec,
            human_handoff_enabled=data.human_handoff_enabled,
            handoff_number=data.handoff_number,
            business_hours=data.business_hours,
            llm_config=data.llm_config,
            call_recording_enabled=data.call_recording_enabled,
        )
        self.db.add(agent)
        await self.db.commit()
        return await self.get_agent(organization_id, agent.id)

    async def update_agent(self, organization_id: str, agent_id: str, data: AgentUpdateRequest) -> Agent:
        agent = await self.get_agent(organization_id, agent_id)
        update_dict = data.model_dump(exclude_unset=True)
        for key, value in update_dict.items():
            setattr(agent, key, value)
        agent.updated_at = utcnow()
        await self.db.commit()
        return await self.get_agent(organization_id, agent.id)

    async def delete_agent(self, organization_id: str, agent_id: str) -> None:
        agent = await self.get_agent(organization_id, agent_id)
        agent.deleted_at = utcnow()
        agent.status = AgentStatus.ARCHIVED
        await self.db.commit()

    # ── Tools ──────────────────────────────────────────────────────────────

    async def list_tools(self, organization_id: str, agent_id: str) -> list[AgentTool]:
        agent = await self.get_agent(organization_id, agent_id)
        return list(agent.tools)

    async def add_tool(self, organization_id: str, agent_id: str, data: AgentToolCreate) -> AgentTool:
        agent = await self.get_agent(organization_id, agent_id)

        # Check for unique tool name per agent
        existing = await self.db.execute(
            select(AgentTool.id).where(AgentTool.agent_id == agent.id, AgentTool.name == data.name)
        )
        if existing.scalar_one_or_none():
            raise ConflictError(f"A tool named '{data.name}' already exists for this agent")

        encrypted_auth = encrypt_secret(data.auth_value) if data.auth_value else None
        tool = AgentTool(
            id=new_id(),
            agent_id=agent.id,
            name=data.name,
            description=data.description,
            method=data.method,
            endpoint_url=data.endpoint_url,
            headers=data.headers,
            auth_value_encrypted=encrypted_auth,
            params_schema=data.params_schema,
            is_active=data.is_active,
        )
        self.db.add(tool)
        await self.db.commit()
        await self.db.refresh(tool)
        return tool

    async def update_tool(
        self, organization_id: str, agent_id: str, tool_id: str, data: AgentToolUpdate
    ) -> AgentTool:
        await self.get_agent(organization_id, agent_id)
        stmt = select(AgentTool).where(AgentTool.id == tool_id, AgentTool.agent_id == agent_id)
        tool = (await self.db.execute(stmt)).scalar_one_or_none()
        if not tool:
            raise NotFoundError("Tool not found")

        update_dict = data.model_dump(exclude_unset=True)
        if "auth_value" in update_dict:
            raw_auth = update_dict.pop("auth_value")
            tool.auth_value_encrypted = encrypt_secret(raw_auth) if raw_auth else None

        for key, value in update_dict.items():
            setattr(tool, key, value)

        await self.db.commit()
        await self.db.refresh(tool)
        return tool

    async def delete_tool(self, organization_id: str, agent_id: str, tool_id: str) -> None:
        await self.get_agent(organization_id, agent_id)
        stmt = select(AgentTool).where(AgentTool.id == tool_id, AgentTool.agent_id == agent_id)
        tool = (await self.db.execute(stmt)).scalar_one_or_none()
        if not tool:
            raise NotFoundError("Tool not found")
        await self.db.delete(tool)
        await self.db.commit()

    # ── Knowledge Base Links ───────────────────────────────────────────────

    async def attach_knowledge_base(self, organization_id: str, agent_id: str, knowledge_base_id: str) -> None:
        agent = await self.get_agent(organization_id, agent_id)

        kb_stmt = select(KnowledgeBase.id).where(
            KnowledgeBase.id == knowledge_base_id,
            KnowledgeBase.organization_id == organization_id,
        )
        if not (await self.db.execute(kb_stmt)).scalar_one_or_none():
            raise NotFoundError("Knowledge Base not found")

        link_stmt = select(agent_knowledge_bases.c.agent_id).where(
            agent_knowledge_bases.c.agent_id == agent.id,
            agent_knowledge_bases.c.knowledge_base_id == knowledge_base_id,
        )
        if (await self.db.execute(link_stmt)).scalar_one_or_none():
            return  # already attached, idempotent

        await self.db.execute(
            insert(agent_knowledge_bases).values(agent_id=agent.id, knowledge_base_id=knowledge_base_id)
        )
        await self.db.commit()

    async def detach_knowledge_base(self, organization_id: str, agent_id: str, knowledge_base_id: str) -> None:
        await self.get_agent(organization_id, agent_id)
        await self.db.execute(
            delete(agent_knowledge_bases).where(
                agent_knowledge_bases.c.agent_id == agent_id,
                agent_knowledge_bases.c.knowledge_base_id == knowledge_base_id,
            )
        )
        await self.db.commit()

    # ── Simulation & Test ──────────────────────────────────────────────────

    async def test_agent(
        self,
        organization_id: str,
        agent_id: str,
        caller_utterance: str,
        history: list[dict[str, str]],
        llm_router: LLMRouter,
    ) -> AgentTestResponse:
        agent = await self.get_agent(organization_id, agent_id)

        # 1. RAG retrieval if agent has knowledge bases attached
        rag_context: list[str] = []
        try:
            from app.ai.registry import ai_registry
            embedder = ai_registry.embeddings
            chunks = await retrieve_context(
                self.db,
                embedder,
                organization_id=organization_id,
                agent_id=agent.id,
                query=caller_utterance,
                top_k=3,
            )
            rag_context = [chunk.content for chunk in chunks]
        except Exception:
            rag_context = []

        # 2. Build system prompt
        from app.voice.language import build_multilingual_system_prompt

        system_prompt = build_multilingual_system_prompt(
            agent_name=agent.name,
            base_prompt=agent.system_prompt or "",
            tone=agent.tone,
            language=agent.language,
            rag_context=rag_context,
        )

        messages: list[ChatMessage] = [ChatMessage(role="system", content=system_prompt)]
        for turn in history[-6:]:
            messages.append(ChatMessage(role=turn.get("role", "user"), content=turn.get("content", "")))
        messages.append(ChatMessage(role="user", content=caller_utterance))

        # 3. Call LLM through router
        preferred_model = agent.llm_config.get("model") if agent.llm_config else None
        temperature = float(agent.llm_config.get("temperature", 0.7)) if agent.llm_config else 0.7
        max_tokens = int(agent.llm_config.get("max_tokens", 150)) if agent.llm_config else 150

        start_time = time.perf_counter()
        response = await llm_router.chat(
            messages,
            preferred=preferred_model,
            temperature=temperature,
            max_tokens=max_tokens,
            user=agent.id,
        )
        latency_ms = (time.perf_counter() - start_time) * 1000

        return AgentTestResponse(
            agent_response=response.content,
            model=response.model,
            provider=response.provider,
            latency_ms=round(latency_ms, 2),
            knowledge_context_used=rag_context,
        )
