import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from app.models.enums import KnowledgeDocumentStatus, KnowledgeDocumentType
from app.tasks.embedding_tasks import clean_html_text, _async_process_document


def test_clean_html_text():
    html = """
    <html>
        <head><title>Test</title><style>body { color: red; }</style></head>
        <body>
            <h1>Heading</h1>
            <script>alert("hello");</script>
            <p>This is a paragraph with <b>bold</b> text.</p>
        </body>
    </html>
    """
    cleaned = clean_html_text(html)
    assert "Heading" in cleaned
    assert "This is a paragraph with bold text." in cleaned
    assert "body { color: red; }" not in cleaned
    assert "alert(" not in cleaned


@pytest.mark.asyncio
async def test_async_process_document_success():
    fake_doc_id = "doc_123"
    fake_org_id = "org_456"

    # Mock KnowledgeDocument and KnowledgeBase
    mock_kb = MagicMock()
    mock_kb.organization_id = fake_org_id

    mock_doc = MagicMock()
    mock_doc.id = fake_doc_id
    mock_doc.status = KnowledgeDocumentStatus.PENDING
    mock_doc.type = KnowledgeDocumentType.TEXT
    mock_doc.title = "Support FAQ"
    mock_doc.raw_content = "Vocai provides AI voice agents for enterprise phone calls. " * 30
    mock_doc.knowledge_base = mock_kb

    mock_db = AsyncMock()
    mock_scalar_result = MagicMock()
    mock_scalar_result.scalar_one_or_none.return_value = mock_doc
    mock_db.execute.return_value = mock_scalar_result

    # Mock AI Registry & Embeddings
    fake_embeddings = [[0.1] * 384]

    with (
        patch("app.tasks.embedding_tasks.task_session") as mock_session_ctx,
        patch("app.tasks.embedding_tasks.task_ai_registry") as mock_ai_ctx,
        patch("app.tasks.embedding_tasks.replace_document_chunks") as mock_replace,
    ):
        # Configure task_session async context manager
        mock_session_ctx.return_value.__aenter__.return_value = mock_db

        # Configure task_ai_registry async context manager
        mock_ai = MagicMock()
        mock_ai.embeddings.embed_documents = AsyncMock(return_value=fake_embeddings)
        mock_ai_ctx.return_value.__aenter__.return_value = mock_ai

        result = await _async_process_document(fake_doc_id)

        assert result["status"] == "ready"
        assert result["document_id"] == fake_doc_id
        assert result["chunk_count"] > 0

        # Assert document status was marked READY
        assert mock_doc.status == KnowledgeDocumentStatus.READY
        assert mock_doc.chunk_count > 0

        # Assert replace_document_chunks was called with correct org_id and document_id
        mock_replace.assert_called_once()
        call_kwargs = mock_replace.call_args.kwargs
        assert call_kwargs["organization_id"] == fake_org_id
        assert call_kwargs["document_id"] == fake_doc_id


@pytest.mark.asyncio
async def test_async_process_document_failure_marks_failed():
    fake_doc_id = "doc_error_test"

    mock_doc = MagicMock()
    mock_doc.id = fake_doc_id
    mock_doc.status = KnowledgeDocumentStatus.PENDING
    mock_doc.type = KnowledgeDocumentType.URL
    mock_doc.source_url = None  # Missing URL should trigger error
    mock_doc.raw_content = None

    mock_db = AsyncMock()
    mock_scalar_result = MagicMock()
    mock_scalar_result.scalar_one_or_none.return_value = mock_doc
    mock_db.execute.return_value = mock_scalar_result

    with patch("app.tasks.embedding_tasks.task_session") as mock_session_ctx:
        mock_session_ctx.return_value.__aenter__.return_value = mock_db

        with pytest.raises(ValueError, match="has no source_url"):
            await _async_process_document(fake_doc_id)

        assert mock_doc.status == KnowledgeDocumentStatus.FAILED
        assert "has no source_url" in mock_doc.error_message
