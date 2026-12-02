"""
Unit tests for dynamic multilingual voice pipeline (English, Hindi, Marathi, Hinglish).
"""

import json
from unittest.mock import AsyncMock

import pytest

from app.voice.language import (
    build_multilingual_system_prompt,
    detect_language_for_tts,
    normalize_stt_language,
)
from app.voice.pipeline import VoicePipelineSession
from app.voice.stt_client import DeepgramStreamingSTT
from app.voice.tts_client import CartesiaStreamingTTS, MockStreamingTTS, SarvamStreamingTTS


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent_messages: list[str] = []

    async def send(self, msg: str) -> None:
        self.sent_messages.append(msg)


def test_detect_language_for_tts() -> None:
    # 1. English
    assert detect_language_for_tts("Hello, how can I help you today?") == "en"
    assert detect_language_for_tts("Your appointment is scheduled for tomorrow at 4 PM.") == "en"

    # 2. Devanagari Hindi
    assert detect_language_for_tts("नमस्ते, मैं आपकी क्या सहायता कर सकता हूँ?") == "hi"

    # 3. Devanagari Marathi
    assert detect_language_for_tts("नमस्कार, मी तुम्हाला कशी मदत करू शकतो? काय माहिती पाहिजे?") == "mr"

    # 4. Romanized Hindi & Hinglish
    assert detect_language_for_tts("Haan bilkul, main aapki help kar deta hoon.") == "hi"
    assert detect_language_for_tts("Mujhe subscription details batao please.") == "hi"

    # 5. Romanized Marathi & Marathi-English mix
    assert detect_language_for_tts("Kasa ahes? Mala bill baddal mahiti sanga.") == "mr"
    assert detect_language_for_tts("Tumhi aamhi milun he kaam karuya.") == "mr"
    assert detect_language_for_tts("Mala plan upgrade karaycha aahe please.") == "mr"


def test_build_multilingual_system_prompt() -> None:
    prompt = build_multilingual_system_prompt(
        agent_name="Priya",
        base_prompt="You are a customer support agent.",
        tone="polite and friendly",
        language="auto",
        rag_context=["Pricing plan starts at 499 INR."],
    )

    assert "Priya" in prompt
    assert "You are a customer support agent." in prompt
    assert "polite and friendly" in prompt
    assert "CRITICAL MULTILINGUAL & CODE-SWITCHING RULES" in prompt
    assert "DYNAMIC LANGUAGE MIRRORING" in prompt
    assert "MARATHI & MARATHI CODE-MIXING" in prompt
    assert "Pricing plan starts at 499 INR." in prompt


def test_normalize_stt_language() -> None:
    assert normalize_stt_language("auto") == "multi"
    assert normalize_stt_language("multi") == "multi"
    assert normalize_stt_language("multilingual") == "multi"
    assert normalize_stt_language("en-IN") == "multi"
    assert normalize_stt_language("hi-IN") == "multi"
    assert normalize_stt_language(None) == "multi"
    assert normalize_stt_language("fr") == "fr"


def test_deepgram_stt_multilingual_url() -> None:
    stt = DeepgramStreamingSTT(api_key="test_key", language="auto")
    url = stt.build_ws_url()
    assert "language=multi" in url
    assert "model=nova-3" in url


def test_cartesia_tts_dynamic_language() -> None:
    tts = CartesiaStreamingTTS(api_key="test_key", voice_id="test_voice")

    # 1. English text
    payload_en = tts.build_payload("Hello, welcome to Vocai.", context_id="ctx_1", is_final=False, language="en")
    assert payload_en["language"] == "en"

    # 2. Hindi text
    payload_hi = tts.build_payload("नमस्ते, मैं आपकी क्या मदद करूँ?", context_id="ctx_2", is_final=True, language="hi")
    assert payload_hi["language"] == "hi"

    # 3. Auto-detected Hindi via Devanagari
    payload_auto = tts.build_payload("नमस्ते", context_id="ctx_3", is_final=True)
    assert payload_auto["language"] == "hi"


def test_sarvam_tts_dynamic_language() -> None:
    tts = SarvamStreamingTTS(api_key="test_key")

    # 1. Marathi routing
    payload_mr = tts.build_payload("नमस्कार", language="mr")
    assert payload_mr["target_language_code"] == "mr-IN"

    # 2. Hindi routing
    payload_hi = tts.build_payload("नमस्ते", language="hi")
    assert payload_hi["target_language_code"] == "hi-IN"

    # 3. English routing
    payload_en = tts.build_payload("Hello", language="en")
    assert payload_en["target_language_code"] == "en-IN"


