"""
Comprehensive tests for Track B2 — Exotel Telephony & Celery Workers:
  * Celery app configuration (5 queues, routes, beat schedule)
  * Exotel passthru webhook, status callback, Indian E.164 normalization & outbound dialer
  * Twilio signature verification & TwiML stream XML
  * Campaign calling-window evaluation, DNC skipping & paced dialing
  * Knowledge Base document chunking & 384-d OpenAI embedding task
  * Post-call Gemini analysis, HMAC-SHA256 webhook signing & 5-step exponential backoff
  * Billing usage rollup & cost estimation
"""

from __future__ import annotations

import base64
from datetime import date, datetime, time
from decimal import Decimal
import hashlib
import hmac
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from pydantic import SecretStr
import pytest
from starlette.requests import Request

from app.ai.types import LLMResponse, LLMUsage
from app.celery_app import (
    CELERY_BEAT_SCHEDULE,
    CELERY_TASK_ROUTES,
    QUEUE_NAMES,
    celery_app,
)
from app.config import WEBHOOK_RETRY_DELAYS_SECONDS, settings
from app.core.security import encrypt_secret
from app.main import app
from app.models import (
    Agent,
    Call,
    CallTranscript,
    Campaign,
    CampaignContact,
    Contact,
    ExotelContact,
    KnowledgeDocument,
    PhoneNumber,
    WebhookDelivery,
    WebhookEndpoint,
)
from app.models.enums import (
    AgentStatus,
    CallDirection,
    CallStatus,
    CampaignContactStatus,
    CampaignStatus,
    ContactStatus,
    KnowledgeDocumentStatus,
    KnowledgeDocumentType,
    PhoneNumberDirection,
    Sentiment,
    TelephonyProviderName,
    WebhookDeliveryStatus,
)
from app.tasks.billing_tasks import _estimate_cost_usd, _month_bounds
from app.tasks.campaign_tasks import _dial_contact_async, is_within_calling_window
from app.tasks.embedding_tasks import _process_document_async
from app.tasks.post_call_tasks import (
    _analyze_call_async,
    _deliver_webhook_async,
    sign_webhook_payload,
)
from app.telephony import (
    build_twiml_stream_xml,
    dial_exotel_outbound,
    map_exotel_status,
    normalize_indian_e164,
    verify_twilio_signature,
)
from app.telephony.exotel_handler import (
    exotel_passthru_webhook,
    exotel_status_webhook,
)
from app.telephony.plivo_handler import build_plivo_stream_xml


class _ScalarResult:
    def __init__(self, value: Any = None, items: list[Any] | None = None) -> None:
        self._value = value
        self._items = items if items is not None else ([value] if value is not None else [])

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalar_one(self) -> Any:
        return self._value

    def scalars(self) -> "_ScalarResult":
        return self

    def all(self) -> list[Any]:
        return list(self._items)

    def first(self) -> Any:
        return self._value


class _DummyRedis:
    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.hashes: dict[str, dict[str, Any]] = {}

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def incr(self, key: str) -> int:
        val = int(self.store.get(key, 0)) + 1
        self.store[key] = val
        return val

    async def decr(self, key: str) -> int:
        val = max(0, int(self.store.get(key, 0)) - 1)
        self.store[key] = val
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        return True

    async def hset(self, key: str, field: str, value: str) -> int:
        self.hashes.setdefault(key, {})[field] = value
        return 1

    async def hdel(self, key: str, field: str) -> int:
        self.hashes.get(key, {}).pop(field, None)
        return 1

    async def hincrby(self, key: str, field: str, amount: int) -> int:
        bucket = self.hashes.setdefault(key, {})
        bucket[field] = int(bucket.get(field, 0)) + amount
        return bucket[field]

    async def hincrbyfloat(self, key: str, field: str, amount: float) -> float:
        bucket = self.hashes.setdefault(key, {})
        bucket[field] = round(float(bucket.get(field, 0.0)) + amount, 4)
        return bucket[field]

    def register_script(self, _lua: str) -> Any:
        async def _run_script(keys: list[str], args: list[Any]) -> list[ int]:
            return [1, int(args[1]) - 1, 0]

        return _run_script


# ── 1. Celery Configuration & Route Registration ─────────────────────────────


def test_celery_queues_routes_and_beat_schedule() -> None:
    assert QUEUE_NAMES == ("campaigns", "embeddings", "ai", "billing", "webhooks")
    assert CELERY_TASK_ROUTES["app.tasks.campaign_tasks.*"] == {"queue": "campaigns"}
    assert CELERY_TASK_ROUTES["app.tasks.embedding_tasks.*"] == {"queue": "embeddings"}
    assert CELERY_TASK_ROUTES["app.tasks.post_call_tasks.*"] == {"queue": "ai"}
    assert CELERY_TASK_ROUTES["app.tasks.post_call_tasks.dispatch_call_webhooks"] == {"queue": "webhooks"}
    assert CELERY_TASK_ROUTES["app.tasks.billing_tasks.*"] == {"queue": "billing"}
    assert "tick-active-campaigns-every-5s" in CELERY_BEAT_SCHEDULE
    assert "sync-usage-records-hourly" in CELERY_BEAT_SCHEDULE
    assert "retry-pending-webhooks-every-30s" in CELERY_BEAT_SCHEDULE
    assert celery_app.conf.timezone == "UTC"


def test_telephony_webhook_routes_registered_on_app() -> None:
    registered_paths = {getattr(r, "path", None) for r in app.routes}
    assert "/webhooks/exotel/passthru" in registered_paths
    assert "/webhooks/exotel/status" in registered_paths
    assert "/webhooks/twilio/voice" in registered_paths
    assert "/webhooks/twilio/status" in registered_paths
    assert "/webhooks/plivo/voice" in registered_paths
    assert "/webhooks/plivo/status" in registered_paths


# ── 2. Exotel Helpers, Passthru, Status & Outbound Dialing ───────────────────


def test_normalize_indian_e164_and_status_mapping() -> None:
    assert normalize_indian_e164("09876543210") == "+919876543210"
    assert normalize_indian_e164("9876543210") == "+919876543210"
    assert normalize_indian_e164("919876543210") == "+919876543210"
    assert normalize_indian_e164("+91 98765-43210") == "+919876543210"
    assert normalize_indian_e164("") == ""

    assert map_exotel_status("completed") == CallStatus.COMPLETED
    assert map_exotel_status("in-progress") == CallStatus.IN_PROGRESS
    assert map_exotel_status("no-answer") == CallStatus.NO_ANSWER
    assert map_exotel_status("busy") == CallStatus.BUSY
    assert map_exotel_status("failed") == CallStatus.FAILED


async def test_exotel_passthru_outbound_call_connect() -> None:
    call = Call(
        id="call_exo_01",
        organization_id="org_01",
        agent_id="agent_01",
        phone_number_id="pn_01",
        direction=CallDirection.OUTBOUND,
        status=CallStatus.DIALING,
        from_number="+912240001111",
        to_number="+919876543210",
    )
    call.agent = Agent(id="agent_01", organization_id="org_01", name="Neha")
    call.contact = None
    call.campaign = None

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult(call))
    redis = _DummyRedis()

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/webhooks/exotel/passthru",
        "query_string": b"CallSid=exo_sid_999&CustomField=call_exo_01&From=09876543210&To=02240001111",
        "headers": [],
    }
    request = Request(scope)
    resp = await exotel_passthru_webhook(request=request, db=db, redis=redis)  # type: ignore[arg-type]
    assert resp.status_code == 200
    body = json.loads(resp.body.decode("utf-8"))
    assert body["call_id"] == "call_exo_01"
    assert body["url"].endswith("/voice/ws/call_exo_01")
    assert call.status == CallStatus.IN_PROGRESS
    assert call.telephony_call_sid == "exo_sid_999"
    assert "call_exo_01" in redis.hashes.get("org:org_01:live_calls", {})


async def test_exotel_status_webhook_completes_call_and_releases_slot() -> None:
    campaign = Campaign(
        id="camp_01",
        organization_id="org_01",
        name="EMI Recovery",
        agent_id="agent_01",
        phone_number_id="pn_01",
        status=CampaignStatus.RUNNING,
        total_contacts=10,
        completed_contacts=2,
    )
    call = Call(
        id="call_exo_02",
        organization_id="org_01",
        agent_id="agent_01",
        campaign_id="camp_01",
        contact_id="cont_01",
        phone_number_id="pn_01",
        direction=CallDirection.OUTBOUND,
        status=CallStatus.IN_PROGRESS,
        from_number="+912240001111",
        to_number="+919876543210",
        telephony_call_sid="exo_sid_100",
        started_at=datetime(2026, 9, 30, 10, 0, 0),
    )
    call.campaign = campaign

    cc = CampaignContact(
        id="cc_01",
        campaign_id="camp_01",
        contact_id="cont_01",
        status=CampaignContactStatus.IN_PROGRESS,
        attempt_count=1,
        call_id="call_exo_02",
    )

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[_ScalarResult(call), _ScalarResult(cc)])
    redis = _DummyRedis()
    redis.store["concurrent_calls:org_01"] = 2
    await redis.hset("org:org_01:live_calls", "call_exo_02", "{}")

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/webhooks/exotel/status",
        "query_string": (
            b"CallSid=exo_sid_100&CustomField=call_exo_02&Status=completed"
            b"&ConversationDuration=95&RecordingUrl=https://recordings.exotel.com/rec1.mp3"
        ),
        "headers": [],
    }
    request = Request(scope)
    result = await exotel_status_webhook(request=request, db=db, redis=redis)  # type: ignore[arg-type]
    assert result["ok"] is True
    assert result["status"] == "COMPLETED"
    assert call.status == CallStatus.COMPLETED
    assert call.duration_sec == 95
    assert cc.status == CampaignContactStatus.COMPLETED
    assert campaign.completed_contacts == 3
    assert redis.store["concurrent_calls:org_01"] == 1
    assert "call_exo_02" not in redis.hashes.get("org:org_01:live_calls", {})


async def test_dial_exotel_outbound_sends_connect_request() -> None:
    captured_form: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert "/v1/Accounts/exotel_test_sid/Calls/connect.json" in str(request.url)
        raw = request.content.decode("utf-8")
        for pair in raw.split("&"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                captured_form[k] = v
        return httpx.Response(200, json={"Call": {"Sid": "exotel_call_sid_777"}})

    exo_contact = ExotelContact(
        id="ec_1",
        contact_id="cont_1",
        virtual_number="+912249998888",
        caller_id="+912249998888",
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult(exo_contact))
    redis = _DummyRedis()

    with (
        patch.object(settings, "EXOTEL_ACCOUNT_SID", "exotel_test_sid"),
        patch.object(settings, "EXOTEL_API_KEY", SecretStr("exo_key")),
        patch.object(settings, "EXOTEL_API_TOKEN", SecretStr("exo_token")),
    ):
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            sid = await dial_exotel_outbound(
                call_id="call_out_1",
                to_number="09876543210",
                from_number="+912240001111",
                contact_id="cont_1",
                db=db,
                redis=redis,  # type: ignore[arg-type]
                http_client=client,
            )
            assert sid == "exotel_call_sid_777"
            assert captured_form["CustomField"] == "call_out_1"
            assert "919876543210" in captured_form["From"]
            assert "912249998888" in captured_form["CallerId"]


# ── 3. Twilio & Plivo Helpers ────────────────────────────────────────────────


def test_twilio_signature_and_stream_xml() -> None:
    url = "https://api.vocai.in/webhooks/twilio/voice"
    params = {"CallSid": "CA12345", "From": "+919876543210", "To": "+912240001111"}
    token = "twilio_secret_auth_token"

    raw = url + "CallSidCA12345From+919876543210To+912240001111"
    sig = base64.b64encode(hmac.new(token.encode(), raw.encode(), hashlib.sha1).digest()).decode("ascii")

    assert verify_twilio_signature(url, params, sig, token) is True
    assert verify_twilio_signature(url, params, "invalid_sig", token) is False

    twiml = build_twiml_stream_xml("call_tw_1")
    assert "/voice/ws/call_tw_1" in twiml
    assert "<Stream" in twiml

    plivo_xml = build_plivo_stream_xml("call_pl_1")
    assert "/voice/ws/call_pl_1" in plivo_xml
    assert "audio/x-mulaw;rate=8000" in plivo_xml


# ── 4. Campaign Calling Window & DNC Dialing ─────────────────────────────────


def test_is_within_calling_window_ist() -> None:
    campaign = Campaign(
        id="camp_win",
        organization_id="org_1",
        name="Daytime Campaign",
        agent_id="a_1",
        phone_number_id="p_1",
        timezone="Asia/Kolkata",
        calling_days=["mon", "tue", "wed", "thu", "fri"],
        calling_window_start=time(9, 0),
        calling_window_end=time(18, 0),
        start_date=date(2026, 9, 1),
    )
    # 2026-09-30 is a Wednesday. 06:00 UTC = 11:30 IST (inside 09:00-18:00 window)
    wed_1130_ist = datetime(2026, 9, 30, 6, 0, 0)
    assert is_within_calling_window(campaign, wed_1130_ist) is True

    # 2026-09-30 15:00 UTC = 20:30 IST (outside 09:00-18:00 window)
    wed_2030_ist = datetime(2026, 9, 30, 15, 0, 0)
    assert is_within_calling_window(campaign, wed_2030_ist) is False

    # 2026-09-27 is a Sunday (outside mon-fri)
    sun_1130_ist = datetime(2026, 9, 27, 6, 0, 0)
    assert is_within_calling_window(campaign, sun_1130_ist) is False


async def test_dial_contact_skips_dnc_contact() -> None:
    campaign = Campaign(
        id="camp_dnc",
        organization_id="org_1",
        name="Test Campaign",
        agent_id="a_1",
        phone_number_id="p_1",
        status=CampaignStatus.RUNNING,
        timezone="UTC",
        calling_days=["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
    )
    contact = Contact(
        id="cont_dnc",
        organization_id="org_1",
        phone_number="+919876543210",
        status=ContactStatus.DO_NOT_CALL,
    )
    cc = CampaignContact(
        id="cc_dnc",
        campaign_id="camp_dnc",
        contact_id="cont_dnc",
        status=CampaignContactStatus.QUEUED,
        attempt_count=0,
    )
    cc.campaign = campaign
    cc.contact = contact

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult(cc))
    redis = _DummyRedis()

    res = await _dial_contact_async("cc_dnc", db, redis)  # type: ignore[arg-type]
    assert res["status"] == CampaignContactStatus.DNC_SKIPPED.value
    assert cc.status == CampaignContactStatus.DNC_SKIPPED


# ── 5. Embedding Tasks (384-d OpenAI Embeddings) ─────────────────────────────


async def test_process_document_chunks_and_embeds_384d() -> None:
    doc = KnowledgeDocument(
        id="doc_1",
        knowledge_base_id="kb_1",
        type=KnowledgeDocumentType.TEXT,
        title="EMI Policy",
        raw_content="Customers can pay overdue EMI via UPI or netbanking within 3 days of due date.",
        status=KnowledgeDocumentStatus.PENDING,
    )

    class _FakeEmbedder:
        name = "openai"
        dimension = 384

        async def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.01] * 384 for _ in texts]

        async def embed_query(self, text: str) -> list[float]:
            return [0.01] * 384

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult((doc, "org_1")))

    with patch("app.tasks.embedding_tasks.replace_document_chunks", new=AsyncMock(return_value=1)) as mock_replace:
        res = await _process_document_async("doc_1", db, embeddings=_FakeEmbedder())
        assert res["status"] == KnowledgeDocumentStatus.READY.value
        assert res["chunk_count"] == 1
        mock_replace.assert_awaited_once()
        passed_chunks = mock_replace.call_args.kwargs["chunks"]
        assert len(passed_chunks) == 1
        assert len(passed_chunks[0].embedding) == 384


# ── 6. Post-Call Analysis & Webhook HMAC Backoff ─────────────────────────────


async def test_analyze_call_parses_gemini_json_and_saves_analysis() -> None:
    call = Call(
        id="call_an_1",
        organization_id="org_1",
        agent_id="agent_1",
        phone_number_id="pn_1",
        direction=CallDirection.OUTBOUND,
        status=CallStatus.COMPLETED,
        from_number="+912240001111",
        to_number="+919876543210",
        duration_sec=120,
        started_at=datetime(2026, 9, 30, 10, 0, 0),
    )
    call.agent = Agent(id="agent_1", organization_id="org_1", name="Neha")
    call.contact = None
    call.analysis = None
    call.transcript = CallTranscript(
        id="tr_1",
        call_id="call_an_1",
        raw_transcript="AGENT: Hello Rahul, your EMI of Rs 5000 is due.\nCALLER: I will pay Rs 5000 by Friday.",
        turns=[],
    )

    fake_llm_router = MagicMock()
    fake_llm_router.chat = AsyncMock(
        return_value=LLMResponse(
            content=json.dumps(
                {
                    "summary": "Customer agreed to pay Rs 5,000 EMI by Friday.",
                    "sentiment": "POSITIVE",
                    "disposition": "PAYMENT_AGREED",
                    "extracted_data": {"promised_amount": 5000, "day": "Friday"},
                    "next_action": "Send UPI payment link on Friday morning.",
                }
            ),
            provider="gemini",
            model="gemini-2.5-flash",
            usage=LLMUsage(prompt_tokens=80, completion_tokens=45, total_tokens=125),
        )
    )

    db = AsyncMock()
    db.add = MagicMock()
    db.execute = AsyncMock(return_value=_ScalarResult(call))
    redis = _DummyRedis()

    with patch("app.tasks.post_call_tasks._dispatch_call_webhooks_async", new=AsyncMock(return_value={"deliveries": 0})):
        res = await _analyze_call_async("call_an_1", db, llm_router=fake_llm_router, redis=redis)  # type: ignore[arg-type]
        assert res["status"] == "ANALYZED"
        assert res["sentiment"] == Sentiment.POSITIVE.value
        assert res["disposition"] == "PAYMENT_AGREED"
        assert call.analysis is not None
        assert call.analysis.summary == "Customer agreed to pay Rs 5,000 EMI by Friday."
        assert call.analysis.groq_model_used == "gemini:gemini-2.5-flash"
        assert call.groq_llm_tokens == 125


async def test_webhook_delivery_hmac_signature_and_backoff_ladder() -> None:
    secret = "whsec_super_secret_signing_key"
    endpoint = WebhookEndpoint(
        id="ep_1",
        organization_id="org_1",
        url="https://customer.example.com/webhooks/vocai",
        events=["call.completed"],
        secret_encrypted=encrypt_secret(secret),
        is_active=True,
    )
    delivery = WebhookDelivery(
        id="deliv_1",
        webhook_endpoint_id="ep_1",
        event_type="call.completed",
        payload={"event": "call.completed", "call": {"id": "call_1"}},
        status=WebhookDeliveryStatus.PENDING,
        attempt_count=0,
    )
    delivery.endpoint = endpoint

    db = AsyncMock()
    db.execute = AsyncMock(return_value=_ScalarResult(delivery))

    # 1. Simulate HTTP 500 failure -> should schedule retry #1 with 1s delay
    def fail_handler(request: httpx.Request) -> httpx.Response:
        expected_sig = sign_webhook_payload(request.content, secret)
        assert request.headers["X-Vocai-Signature"] == expected_sig
        return httpx.Response(500, text="Internal Server Error")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as fail_client:
        res_fail = await _deliver_webhook_async("deliv_1", db, http_client=fail_client)
        assert res_fail["status"] == WebhookDeliveryStatus.RETRYING.value
        assert res_fail["next_retry_in_seconds"] == WEBHOOK_RETRY_DELAYS_SECONDS[0]
        assert delivery.attempt_count == 1

    # 2. Simulate HTTP 200 success on next attempt -> marks DELIVERED
    def ok_handler(request: httpx.Request) -> httpx.Response:
        expected_sig = sign_webhook_payload(request.content, secret)
        assert request.headers["X-Vocai-Signature"] == expected_sig
        assert request.headers["X-Vocai-Event"] == "call.completed"
        return httpx.Response(200, json={"received": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as ok_client:
        res_ok = await _deliver_webhook_async("deliv_1", db, http_client=ok_client)
        assert res_ok["status"] == WebhookDeliveryStatus.DELIVERED.value
        assert delivery.status == WebhookDeliveryStatus.DELIVERED
        assert delivery.next_retry_at is None
        assert delivery.last_response_code == 200


# ── 7. Billing Usage Estimation & Pluggable Provider Registries ──────────────


def test_billing_cost_estimation_and_month_bounds() -> None:
    start, end = _month_bounds("2026-09")
    assert start == datetime(2026, 9, 1)
    assert end == datetime(2026, 10, 1)

    cost = _estimate_cost_usd(llm_tokens=100_000, stt_seconds=600.0, tts_chars=10_000)
    assert isinstance(cost, Decimal)
    assert cost > Decimal("0.0000")


async def test_pluggable_telephony_and_embedding_registries() -> None:
    from app.ai.registry import (
        AIRegistry,
        register_embedding_provider,
        registered_embedding_providers,
    )
    from app.telephony import (
        dial_outbound_call,
        get_telephony_provider,
        register_telephony_provider,
        registered_telephony_providers,
    )

    # Verify default telephony providers are registered
    assert {"exotel", "twilio", "plivo"}.issubset(set(registered_telephony_providers()))
    assert get_telephony_provider("EXOTEL").name == "exotel"

    # Register a custom telephony provider dynamically and verify dispatch
    class _CustomTelcoAdapter:
        name = "vonage_custom"

        def is_configured(self) -> bool:
            return True

        async def dial_outbound(self, *, call_id: str, to_number: str, from_number: str, **_: object) -> str:
            return f"vonage_sid_{call_id}"

    register_telephony_provider("vonage_custom", lambda: _CustomTelcoAdapter())
    sid = await dial_outbound_call(
        provider="vonage_custom",
        call_id="c_99",
        to_number="+919876543210",
        from_number="+912240001111",
    )
    assert sid == "vonage_sid_c_99"

    # Register a custom embedding provider dynamically and verify AIRegistry resolves it
    class _CustomEmbedder:
        name = "voyage_custom"
        dimension = 384

        async def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.5] * 384 for _ in texts]

        async def embed_documents(self, texts: list[str]) -> list[list[float]]:
            return await self.embed(texts)

        async def embed_query(self, text: str) -> list[float]:
            return [0.5] * 384

    register_embedding_provider("voyage_custom", lambda cfg, client: _CustomEmbedder())
    assert "voyage_custom" in registered_embedding_providers()

    with patch.object(settings, "EMBEDDING_PROVIDER", "voyage_custom"):
        reg = AIRegistry()
        await reg.startup()
        try:
            vecs = await reg.embeddings.embed_documents(["hello world"])
            assert len(vecs) == 1
            assert len(vecs[0]) == 384
        finally:
            await reg.shutdown()

