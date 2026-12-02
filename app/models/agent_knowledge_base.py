"""``agent_knowledge_bases`` — many-to-many link between agents and knowledge bases.

This is the first hop of the RAG tenant-isolation chain:
agent → agent_knowledge_bases → knowledge_bases (organization_id) → documents → chunks.
"""

from sqlalchemy import Column, ForeignKey, Index, String, Table

from app.core.ids import ID_LENGTH
from app.models.base import Base

agent_knowledge_bases = Table(
    "agent_knowledge_bases",
    Base.metadata,
    Column("agent_id", String(ID_LENGTH), ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True),
    Column(
        "knowledge_base_id",
        String(ID_LENGTH),
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    # The composite PK serves agent_id lookups; this serves "which agents use KB x".
    Index("idx_akb_knowledge_base", "knowledge_base_id"),
)
