"""``agents`` — AI voice agent configuration: the core of the platform."""

from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, CheckConstraint, Float, ForeignKey, Index, Integer, String, Text, false, text, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.agent_knowledge_base import agent_knowledge_bases
from app.models.base import Base, IdMixin, SoftDeleteMixin, TimestampMixin, e164_check_sql, enum_type
from app.models.enums import AgentStatus, VoiceProvider

if TYPE_CHECKING:
    from app.models.agent_tool import AgentTool
    from app.models.knowledge_base import KnowledgeBase
    from app.models.organization import Organization
    from app.models.phone_number import PhoneNumber

DEFAULT_LLM_CONFIG: dict[str, Any] = {"temperature": 0.7, "max_tokens": 150, "model": "openai/gpt-oss-120b"}


class Agent(IdMixin, TimestampMixin, SoftDeleteMixin, Base):
    __tablename__ = "agents"
    __table_args__ = (
        Index("idx_agents_org", "organization_id"),
        Index("idx_agents_org_status", "organization_id", "status", postgresql_where=text("deleted_at IS NULL")),
        CheckConstraint("speaking_speed > 0 AND speaking_speed <= 4", name="speaking_speed_range"),
        CheckConstraint("max_call_duration_sec > 0", name="max_call_duration_positive"),
        CheckConstraint("silence_timeout_sec > 0", name="silence_timeout_positive"),
        CheckConstraint("NOT human_handoff_enabled OR handoff_number IS NOT NULL", name="handoff_number_required"),
        CheckConstraint(e164_check_sql("handoff_number"), name="handoff_number_e164"),
    )

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)
    purpose: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[AgentStatus] = mapped_column(
        enum_type(AgentStatus, "status"), default=AgentStatus.DRAFT, server_default=AgentStatus.DRAFT.value
    )

    # Conversation
    system_prompt: Mapped[str] = mapped_column(Text, default="", server_default="")
    greeting: Mapped[str | None] = mapped_column(Text)
    personality: Mapped[str | None] = mapped_column(String(100))
    tone: Mapped[str | None] = mapped_column(String(100))
    objectives: Mapped[list[Any] | None] = mapped_column(JSONB)  # Disposition list
    escalation_rules: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # Handoff trigger phrases

    # Voice
    voice_provider: Mapped[VoiceProvider] = mapped_column(
        enum_type(VoiceProvider, "voice_provider", length=50),
        default=VoiceProvider.GROQ,
        server_default=VoiceProvider.GROQ.value,
    )
    voice_id: Mapped[str] = mapped_column(String(100), default="tara", server_default="tara")
    language: Mapped[str] = mapped_column(String(20), default="en-IN", server_default="en-IN")
    speaking_speed: Mapped[float] = mapped_column(Float, default=1.0, server_default=text("1.0"))

    # Calling behaviour
    max_call_duration_sec: Mapped[int] = mapped_column(Integer, default=600, server_default=text("600"))
    silence_timeout_sec: Mapped[int] = mapped_column(Integer, default=8, server_default=text("8"))
    human_handoff_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    handoff_number: Mapped[str | None] = mapped_column(String(20))
    business_hours: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # {"mon-fri": "09:00-18:00"}

    # Per-agent LLM overrides. Column is named `model_config` per the spec; the
    # attribute is `llm_config` because Pydantic reserves `model_config`.
    llm_config: Mapped[dict[str, Any]] = mapped_column(
        "model_config",
        JSONB,
        default=lambda: dict(DEFAULT_LLM_CONFIG),
        server_default=text("""'{"temperature": 0.7, "max_tokens": 150, "model": "openai/gpt-oss-120b"}'::jsonb"""),
    )
    call_recording_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    organization: Mapped["Organization"] = relationship(back_populates="agents", lazy="raise")
    tools: Mapped[list["AgentTool"]] = relationship(
        back_populates="agent", lazy="raise", cascade="all, delete-orphan", passive_deletes=True
    )
    phone_numbers: Mapped[list["PhoneNumber"]] = relationship(back_populates="agent", lazy="raise")
    knowledge_bases: Mapped[list["KnowledgeBase"]] = relationship(
        secondary=agent_knowledge_bases, back_populates="agents", lazy="raise", passive_deletes=True
    )
