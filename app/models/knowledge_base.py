"""``knowledge_bases`` — a named document collection owned by one org, shareable by its agents.

``organization_id`` here is the tenant anchor for every RAG query.
"""

from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.ids import ID_LENGTH
from app.models.agent_knowledge_base import agent_knowledge_bases
from app.models.base import Base, IdMixin, TimestampMixin

if TYPE_CHECKING:
    from app.models.agent import Agent
    from app.models.knowledge_document import KnowledgeDocument
    from app.models.organization import Organization


class KnowledgeBase(IdMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_bases"
    __table_args__ = (Index("idx_kb_org", "organization_id"),)

    organization_id: Mapped[str] = mapped_column(String(ID_LENGTH), ForeignKey("organizations.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(Text)

    organization: Mapped["Organization"] = relationship(back_populates="knowledge_bases", lazy="raise")
    documents: Mapped[list["KnowledgeDocument"]] = relationship(
        back_populates="knowledge_base", lazy="raise", cascade="all, delete-orphan", passive_deletes=True
    )
    agents: Mapped[list["Agent"]] = relationship(
        secondary=agent_knowledge_bases, back_populates="knowledge_bases", lazy="raise", passive_deletes=True
    )
