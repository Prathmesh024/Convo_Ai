import pytest
from unittest.mock import AsyncMock, MagicMock
from app.voice.session import CallSession, SessionManager
from app.voice.prompt_builder import (
    format_rag_context,
    build_voice_messages,
    VOICE_STYLE_GUIDELINES,
)
from app.services.rag_service import RetrievedChunk


def test_call_session_history_trim():
    session = CallSession(
        call_id="call_123",
        org_id="org_abc",
        agent_id="agent_xyz",
    )
    
    # Add 10 turns (20 messages)
    for i in range(10):
        session.add_user_message(f"User message {i}", max_turns=3)
        session.add_assistant_message(f"Assistant message {i}", max_turns=3)

    # With max_turns=3, maximum stored messages should be 3 * 2 = 6
    assert len(session.history) == 6
    assert session.history[0]["content"] == "User message 7"
    assert session.history[-1]["content"] == "Assistant message 9"


@pytest.mark.asyncio
async def test_session_manager_redis_slot():
    mock_redis = AsyncMock()
    mock_redis.scard.return_value = 2

    # Slot available
    acquired = await SessionManager.acquire_slot(
        mock_redis, "org_1", "call_1", max_concurrent=5
    )
    assert acquired is True
    mock_redis.sadd.assert_called_once_with("org:org_1:live_calls", "call_1")

    # Slot exceeded
    mock_redis.scard.return_value = 5
    rejected = await SessionManager.acquire_slot(
        mock_redis, "org_1", "call_2", max_concurrent=5
    )
    assert rejected is False


@pytest.mark.asyncio
async def test_prompt_builder_with_rag():
    session = CallSession(
        call_id="call_123",
        org_id="org_abc",
        agent_id="agent_xyz",
        system_prompt="You are Vocai Support.",
    )
    session.add_user_message("Hi")
    session.add_assistant_message("Hello, how can I help you today?")

    mock_db = AsyncMock()
    mock_embeddings = AsyncMock()

    mock_chunk = RetrievedChunk(
        chunk_id="chk_1",
        document_id="doc_1",
        document_title="Refund Policy",
        content="Refunds can be requested within 30 days of purchase.",
        distance=0.12,
        metadata={},
    )

    with pytest.MonkeyPatch.context() as mp:
        mock_retrieve = AsyncMock(return_value=[mock_chunk])
        mp.setattr("app.services.rag_service.retrieve_context", mock_retrieve)

        messages = await build_voice_messages(
            session=session,
            user_query="How do I get a refund?",
            db=mock_db,
            embeddings=mock_embeddings,
        )

        assert len(messages) == 4  # System, User(Hi), Assistant, User(latest)
        assert messages[0]["role"] == "system"
        assert "Refunds can be requested within 30 days" in messages[0]["content"]
        assert "Vocai Support" in messages[0]["content"]
        assert messages[-1]["role"] == "user"
        assert messages[-1]["content"] == "How do I get a refund?"
