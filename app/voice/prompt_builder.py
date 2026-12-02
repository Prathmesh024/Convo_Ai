"""Voice Prompt Builder with Knowledge Base RAG Injection.

This module is the exact intersection between telephony speech and RAG:
1. Receives the user speech transcript from STT.
2. Queries pgvector via rag_service.retrieve_context() to fetch relevant knowledge chunks.
3. Injects retrieved chunks into a voice-optimized system prompt.
4. Assembles the conversation turn history (sliding window) for LLMRouter.
"""

import logging
from typing import Any, Dict, List, Optional
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.interfaces import EmbeddingProvider
from app.ai.types import ChatMessage
from app.services import rag_service
from app.voice.session import CallSession

logger = logging.getLogger(__name__)

VOICE_STYLE_GUIDELINES = """
You are speaking live to a caller over a telephone call.
Guidelines:
- Keep responses brief, polite, and natural (1-3 sentences maximum).
- Never use markdown formatting, bullet points, numbered lists, asterisks, or emojis.
- Do not cite document names or chunk IDs.
- If you don't know the answer or the context doesn't mention it, politely offer to connect them with a human specialist.
"""


def format_rag_context(chunks: List[rag_service.RetrievedChunk]) -> str:
    """Format retrieved knowledge chunks into readable context for the LLM."""
    if not chunks:
        return ""
    lines = ["Relevant Information from Knowledge Base:"]
    for i, c in enumerate(chunks, 1):
        clean_content = c.content.strip().replace("\n", " ")
        lines.append(f"{i}. {clean_content}")
    return "\n".join(lines)


async def build_voice_messages(
    session: CallSession,
    user_query: str,
    db: Optional[AsyncSession] = None,
    embeddings: Optional[EmbeddingProvider] = None,
    top_k: int = 3,
) -> List[ChatMessage]:
    """Construct the full message list for the LLM, augmented with RAG context."""
    # 1. Fetch RAG context if DB and embeddings provider are available
    rag_context = ""
    if db is not None and embeddings is not None:
        try:
            chunks = await rag_service.retrieve_context(
                db=db,
                embeddings=embeddings,
                organization_id=session.org_id,
                agent_id=session.agent_id,
                query=user_query,
                top_k=top_k,
            )
            rag_context = format_rag_context(chunks)
        except Exception as exc:
            logger.warning("RAG retrieval failed during call %s: %s", session.call_id, exc)

    # 2. Build voice system prompt
    system_content_parts = [
        session.system_prompt.strip(),
        VOICE_STYLE_GUIDELINES.strip(),
    ]
    if rag_context:
        system_content_parts.append(rag_context)

    full_system_prompt = "\n\n".join(system_content_parts)

    # 3. Assemble chat messages list
    messages: List[ChatMessage] = [
        ChatMessage(role="system", content=full_system_prompt)
    ]

    # Append sliding window conversation history
    for item in session.history:
        messages.append(ChatMessage(role=item["role"], content=item["content"]))

    # Append current user utterance
    messages.append(ChatMessage(role="user", content=user_query))

    return messages
