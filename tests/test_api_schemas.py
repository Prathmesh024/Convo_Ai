"""Test validation of newly added API schemas."""

import pytest
from pydantic import ValidationError

from app.models.enums import AgentStatus, CampaignStatus, ContactStatus, VoiceProvider
from app.schemas.agent import AgentCreateRequest, AgentToolCreate
from app.schemas.campaign import CampaignCreateRequest
from app.schemas.contact import ContactCreateRequest
from app.schemas.knowledge import DocumentCreateText, KnowledgeBaseCreate


def test_agent_schema_valid():
    agent = AgentCreateRequest(
        name="Loan Recovery Neha",
        system_prompt="You are a professional loan recovery agent.",
        voice_provider=VoiceProvider.GROQ,
        voice_id="tara",
        language="en-IN",
    )
    assert agent.name == "Loan Recovery Neha"
    assert agent.status == AgentStatus.DRAFT
    assert agent.llm_config["model"] == "openai/gpt-oss-120b"


def test_agent_tool_schema_name_validation():
    # Valid name
    tool = AgentToolCreate(
        name="check_loan_status",
        description="Check user loan EMI status",
        endpoint_url="https://api.hdfc.com/loans",
    )
    assert tool.name == "check_loan_status"

    # Invalid function name with spaces
    with pytest.raises(ValidationError):
        AgentToolCreate(
            name="check loan status with space",
            description="invalid",
            endpoint_url="https://example.com",
        )


def test_contact_phone_e164_validation():
    # Valid E.164
    contact = ContactCreateRequest(
        phone_number="+919876543210",
        name="Rahul Verma",
    )
    assert contact.phone_number == "+919876543210"
    assert contact.status == ContactStatus.ACTIVE

    # Invalid phone without +
    with pytest.raises(ValidationError):
        ContactCreateRequest(
            phone_number="9876543210",
            name="Rahul Verma",
        )


def test_knowledge_base_schemas():
    kb = KnowledgeBaseCreate(name="EMI Policy 2026", description="Payment terms")
    assert kb.name == "EMI Policy 2026"

    doc = DocumentCreateText(title="FAQ", raw_content="This is the FAQ document content exceeding ten chars.")
    assert doc.title == "FAQ"


def test_campaign_schema_concurrency():
    camp = CampaignCreateRequest(
        name="October Recovery Drive",
        agent_id="ag_12345678901234567890123456",
        phone_number_id="pn_12345678901234567890123456",
        max_concurrency=10,
    )
    assert camp.max_concurrency == 10
    assert "mon" in camp.calling_days


def test_csv_contact_parsing_and_normalization():
    from app.services.contact_service import ContactService

    csv_content = (
        "phone_number,name,email,company,tags,loan_id\n"
        "9876543210,Arjun Mehta,arjun@example.com,NovaBank,\"vip,overdue\",LN-101\n"
        "+919820012345,Sneha Kapoor,sneha@example.com,HDFC,priority,LN-102\n"
        "invalid_phone,Bad Row,bad@example.com,None,,LN-103\n"
    ).encode("utf-8")

    items, errors = ContactService.parse_csv_contacts(csv_content, default_tags=["aug_batch"])
    assert len(items) == 2
    assert len(errors) == 1
    assert items[0].phone_number == "+919876543210"
    assert items[0].name == "Arjun Mehta"
    assert set(items[0].tags) == {"vip", "overdue", "aug_batch"}
    assert items[0].custom_fields == {"loan_id": "LN-101"}


def test_docx_text_extraction_stdlib():
    import io
    import zipfile
    from app.services.knowledge_service import _extract_docx_text

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body>"
            "<w:p><w:r><w:t>Loan Repayment Policy</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>A 5-day grace period applies.</w:t></w:r></w:p>"
            "</w:body></w:document>",
        )
    extracted = _extract_docx_text(buf.getvalue())
    assert "Loan Repayment Policy" in extracted
    assert "5-day grace period" in extracted


def test_track_a2_analytics_and_funnel_schemas():
    from app.models.enums import CallDirection, CallStatus
    from app.schemas.analytics import (
        AgentAnalyticsResponse,
        AgentPerformanceItem,
        DispositionCount,
        SentimentAndDispositionResponse,
    )
    from app.schemas.call import LiveCallItem, LiveCallsResponse
    from app.schemas.campaign import CampaignFunnel, CampaignProgressResponse

    live = LiveCallsResponse(
        items=[
            LiveCallItem(
                id="cl_123",
                agent_id="ag_1",
                agent_name="Ava",
                direction=CallDirection.OUTBOUND,
                status=CallStatus.IN_PROGRESS,
                from_number="+912212345678",
                to_number="+919876543210",
                duration_sec=42,
            )
        ],
        active_count=1,
        max_concurrent_calls=10,
    )
    assert live.active_count == 1
    assert live.items[0].agent_name == "Ava"

    sent = SentimentAndDispositionResponse(
        total_analyzed=10,
        sentiment_breakdown={"POSITIVE": 6, "NEUTRAL": 3, "NEGATIVE": 1},
        disposition_breakdown=[DispositionCount(disposition="payment_agreed", count=5, percentage=50.0)],
    )
    assert sent.disposition_breakdown[0].percentage == 50.0

    ag_resp = AgentAnalyticsResponse(
        items=[
            AgentPerformanceItem(
                agent_id="ag_1",
                agent_name="Loan Recovery Agent",
                status="ACTIVE",
                total_calls=100,
                connected_calls=71,
                completed_calls=63,
                connect_rate=71.0,
                success_rate=63.0,
                avg_duration_sec=185.5,
                positive_sentiment_rate=68.0,
            )
        ]
    )
    assert ag_resp.items[0].connect_rate == 71.0

    prog = CampaignProgressResponse(
        campaign_id="camp_1",
        status=CampaignStatus.RUNNING,
        total_contacts=100,
        completed_contacts=60,
        queued_contacts=20,
        dialing_contacts=5,
        failed_contacts=15,
        progress_percentage=60.0,
        connect_rate=75.0,
        funnel=CampaignFunnel(dialed=80, connected=60, completed=55, payment_agreed=30, disputed=5),
    )
    assert prog.funnel.payment_agreed == 30


def test_track_a2_routes_registered():
    from app.main import app

    route_paths = {getattr(r, "path", "") for r in app.routes}
    expected_paths = {
        "/api/v1/calls/live",
        "/api/v1/calls/export",
        "/api/v1/calls/{call_id}/recording",
        "/api/v1/analytics/overview",
        "/api/v1/analytics/calls",
        "/api/v1/analytics/volume",
        "/api/v1/analytics/sentiment",
        "/api/v1/analytics/agents",
        "/api/v1/campaigns/{campaign_id}/contacts",
        "/api/v1/contacts/import",
        "/api/v1/contacts/import-csv",
        "/api/v1/knowledge/{kb_id}/documents",
    }
    assert expected_paths.issubset(route_paths)

