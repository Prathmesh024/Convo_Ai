"""
Language intelligence and dynamic multilingual adaptation module for real-time voice calls.

Handles:
  1. Multilingual prompt construction (dynamic mirroring of Hindi, Marathi, Hinglish, English).
  2. Sub-millisecond language detection on generated text for TTS routing.
  3. STT language normalization (e.g. multi-language code-switching for Deepgram Nova-3).
"""

from __future__ import annotations

import re

# Devanagari Unicode character range (\u0900 - \u097F)
DEVANAGARI_REGEX = re.compile(r"[\u0900-\u097F]")

# Common words distinguishing Marathi in Devanagari script
MARATHI_DEVANAGARI_WORDS = {
    "आहे", "आहेत", "नाही", "नाहीत", "करा", "सांगा", "माहिती", "तुम्ही", "आपण",
    "कसा", "कशी", "काय", "पाहिजे", "झाला", "झाली", "झाले", "होय", "नक्की",
    "धन्यवाद", "कृपया", "करावे", "मिळेल", "करावे", "द्या"
}

# Common Latin/Romanized Marathi words (Roman script & Marathlish)
MARATHI_ROMAN_WORDS = {
    "ahes", "aahe", "ahe", "aahet", "ahet", "kasa", "kashi", "kase", "kay", "sang",
    "sanga", "mala", "tula", "tumhi", "aamhi", "pahije", "naki", "nakki", "dhanyavad",
    "krupaya", "mhanje", "kiti", "kadhi", "kuthe", "kashala", "asel", "hot", "nahiye",
    "kara", "karaycha", "kela", "keli", "kele", "kahi", "tumche", "aamche", "bolto",
    "bolte", "boltoy"
}

# Common Latin/Romanized Hindi & Hinglish words (Roman script)
HINDI_ROMAN_WORDS = {
    "kya", "kyun", "kaise", "kaisa", "kaisi", "karein", "karna", "karo", "haan",
    "nahi", "accha", "theek", "aap", "aapka", "aapki", "aapke", "hum", "humein",
    "humara", "chahiye", "batao", "bataiye", "hoga", "hogi", "hoge", "raha",
    "rahi", "rahe", "meri", "mera", "mere", "yeh", "woh", "ab", "kab", "kahan",
    "bohot", "bahut", "shukriya", "madad", "bataye", "dijiye"
}

DYNAMIC_LANGUAGE_DIRECTIVE = """
CRITICAL MULTILINGUAL & CODE-SWITCHING RULES:
1. DYNAMIC LANGUAGE MIRRORING:
   - Detect the caller's spoken language, dialect, and code-mixing in their latest utterance on EVERY turn.
   - You must IMMEDIATELY respond in the EXACT same language or language mix the caller used.
2. HINDI / HINGLISH:
   - If the caller speaks Hindi or mixes Hindi and English (Hinglish, e.g., "Mujhe plan details batao please"), reply in natural, conversational Hinglish/Hindi matching their exact mix and tone.
   - You may use natural Romanized Latin script (Hinglish) or Devanagari so it is pronounced smoothly and conversationally over the phone.
3. MARATHI & MARATHI CODE-MIXING:
   - PURE MARATHI: If the caller speaks Marathi (e.g., "Kasa ahes? Mala bill baddal mahiti pahije"), reply in natural, polite Marathi.
   - MARATHI + ENGLISH: If the caller mixes Marathi and English (e.g., "Mala account upgrade karaycha aahe please, options sanga", "Login hot nahiye"), reply in natural conversational Marathi-English mix matching their exact style.
   - MARATHI + HINDI: If the caller blends Marathi and Hindi (e.g., "Kasa aahes bhai, thodi madad chahiye hoti"), reply in that same blended conversational dialect.
4. ENGLISH:
   - If the caller speaks English, reply in English.
5. SEAMLESS MID-CALL SWITCHING:
   - If the caller starts in one language and switches to another (e.g., English -> Hindi, Hindi -> Marathi, or Marathi -> English), IMMEDIATELY switch your response to match their new language.
   - Never force English when the caller is speaking Hindi, Marathi, or mixed dialects.
6. SPOKEN AUDIO FORMATTING:
   - Keep answers short and direct (1-2 concise sentences, under 30 words).
   - Never use bullet points, asterisks, markdown, emojis, or symbols unpronounceable over audio.
"""


def build_multilingual_system_prompt(
    agent_name: str = "Assistant",
    base_prompt: str = "",
    tone: str | None = None,
    language: str | None = "auto",
    rag_context: list[str] | None = None,
) -> str:
    """
    Construct a complete, unified system prompt that equips the agent with
    dynamic multilingual adaptation, persona guidelines, and optional RAG context.
    """
    context_block = ""
    if rag_context:
        context_block = "\n\nKNOWLEDGE BASE CONTEXT (Use strictly when relevant):\n" + "\n---\n".join(rag_context)

    tone_str = tone or "helpful, friendly, and conversational"
    lang_str = language or "auto"
    initial_lang_note = (
        f"Default/Initial Language: {lang_str} (Adapt dynamically to whatever language the caller speaks)."
        if lang_str not in ("auto", "multi", "multilingual")
        else "Multilingual Auto-Detect: Actively mirror the caller's spoken language on every turn."
    )

    prompt_parts = [
        f"You are {agent_name}, a real-time conversational voice agent.",
        f"Role & Guidelines:\n{base_prompt.strip()}" if base_prompt else "Role: Helpful voice assistant.",
        f"Tone: {tone_str}",
        f"Language Mode: {initial_lang_note}",
        DYNAMIC_LANGUAGE_DIRECTIVE.strip(),
        context_block.strip() if context_block else "",
        "VOICE INSTRUCTIONS: This is a live voice call. Keep responses short (1-2 sentences). Never use bullet points, markdown, or emojis.",
    ]

    return "\n\n".join([p for p in prompt_parts if p.strip()])


def detect_language_for_tts(text: str, default_lang: str = "en") -> str:
    """
    Detects whether a sentence to be spoken is Hindi, Marathi, or English.
    Runs in <0.1ms using regex and word-set intersections.

    Returns:
      "hi" for Hindi / Hinglish / Devanagari Hindi
      "mr" for Marathi / Devanagari Marathi
      "en" for English (or the supplied default_lang)
    """
    clean = text.strip()
    if not clean:
        return default_lang

    # 1. Check for Devanagari script characters
    devanagari_chars = DEVANAGARI_REGEX.findall(clean)
    if devanagari_chars:
        words = set(re.findall(r"\b[\u0900-\u097F]+\b", clean))
        if words & MARATHI_DEVANAGARI_WORDS:
            return "mr"
        return "hi"

    # 2. Check for Romanized Latin script words
    tokens = set(re.findall(r"\b[a-zA-Z]+\b", clean.lower()))
    if not tokens:
        return default_lang

    marathi_matches = len(tokens & MARATHI_ROMAN_WORDS)
    hindi_matches = len(tokens & HINDI_ROMAN_WORDS)

    if marathi_matches > 0 and marathi_matches >= hindi_matches:
        return "mr"
    if hindi_matches > 0:
        return "hi"

    return default_lang


def normalize_stt_language(lang_code: str | None) -> str:
    """
    Normalizes agent language configuration into an optimal STT language parameter.
    For multilingual auto-switching (English, Hindi, Hinglish), returns 'multi'.
    """
    if not lang_code:
        return "multi"

    normalized = lang_code.lower().strip()
    if normalized in ("auto", "multi", "multilingual", "en-in", "hi-in", "mr-in"):
        # For Nova-3, 'multi' activates live multilingual code-switching across English, Hindi, etc.
        return "multi"

    return normalized
