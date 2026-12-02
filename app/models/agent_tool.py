"""``agent_tools`` — HTTP tools an agent can call mid-conversation (Groq function calling).

``endpoint_url`` is SSRF-validated at execution time; ``auth_value_encrypted``
holds a Fernet-encrypted bearer key (``app.core.security.encrypt_secret``).
"""

from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, String, Text, UniqueConstraint, text, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.base import Base, CreatedAtMixin, IdMixin, enum_type
from app.models.enums import HttpMethod

if TYPE_CHECKING:
    from app.models.agent import Agent


class AgentTool(IdMixin, CreatedAtMixin, Base):
    __tablename__ = "agent_tools"
    __table_args__ = (
        Index("idx_agent_tools_agent", "agent_id"),
        # The LLM addresses tools by name, so names must be unique per agent.
        UniqueConstraint("agent_id", "name"),
        # Function-calling APIs accept only [a-zA-Z0-9_-]{1,64} as a function name.
        CheckConstraint("name ~ '^[a-zA-Z0-9_-]{1,64}$'", name="function_name_format"),
    )

    agent_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("agents.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text)
    method: Mapped[HttpMethod] = mapped_column(enum_type(HttpMethod, "method", length=10))
    endpoint_url: Mapped[str] = mapped_column(Text)
    headers: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    auth_value_encrypted: Mapped[str | None] = mapped_column(Text)
    params_schema: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())

    agent: Mapped["Agent"] = relationship(back_populates="tools", lazy="raise")
