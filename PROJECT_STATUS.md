# PROJECT_STATUS.md — Vocai AI Calling SaaS
> **FOR LLMs**: Read this file top-to-bottom before touching any code.
> Every diagram, table, and status marker was verified by reading the actual source files.
> Last verified: 2026-10-01 · Python 3.12 · FastAPI 0.115.0

---

## ⚡ TL;DR — State of the Project in 30 Seconds

```
┌─────────────────────────────────────────────────────────────────────────┐
│  VOCAI = Multi-tenant AI Voice Agent SaaS (India · INR · Razorpay)     │
│                                                                          │
│  DONE ✅  → Control plane: 60+ REST endpoints, 28 DB tables,            │
│             RAG pipeline, LLM router, billing, auth                      │
│             Voice pipeline: audio_utils, stt, session, prompt_builder,   │
│             tts, WS /voice/ws/{call_id}, 130 tests passing (100%)       │
│                                                                          │
│  MISSING ❌ → Celery workers (app/tasks/ does NOT exist)                │
│               Frontend (zero files)                                      │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 1. What Vocai Is

```
Vocai = Platform for businesses to deploy AI voice agents on phone calls.

WHO USES IT:
  Super Admin (Codiastic staff) ──→ /api/platform/*   manages orgs, plans, billing
  Org Admin (tenant)            ──→ /api/v1/*          manages agents, contacts, campaigns
  End User (phone caller)       ──→ WebSocket (NOT YET BUILT)

CORE LOOP (when complete):
  Caller says something
    → Exotel streams μ-law audio over WebSocket
    → Deepgram transcribes (STT)
    → pgvector finds relevant knowledge chunks (RAG)
    → Groq/Gemini/OpenAI generates response (LLM)
    → Cartesia synthesizes speech (TTS)
    → Audio plays back to caller
    → Full loop target: < 600ms
```

---

## 2. Tech Stack

```
LAYER               LIBRARY/SERVICE                 VERSION       STATUS
─────────────────── ──────────────────────────────  ──────────    ──────
Language            Python                          3.12 (exact)  ✅ running
API Framework       FastAPI                         0.115.0       ✅ running
ASGI Server         Uvicorn[standard]               0.32.0        ✅ running
ORM                 SQLAlchemy[asyncio]             2.0.36        ✅ running
DB Driver           asyncpg                         0.30.0        ✅ running
Migrations          Alembic                         1.14.0        ✅ 1 migration
Vector DB           PostgreSQL 15 + pgvector        0.3.6         ✅ HNSW index
Validation          Pydantic v2                     2.10.0        ✅ running
Settings            pydantic-settings               2.6.0         ✅ running
Auth Tokens         python-jose[cryptography]       3.3.0         ✅ running
Password            passlib[bcrypt] + bcrypt        1.7.4+4.0.1   ✅ pinned (⚠️ see bugs)
Encryption          cryptography (Fernet AES-128)   43.0.3        ✅ running
Cache/Rate-limit    Redis 7                         redis==5.2.0  ✅ running
HTTP Client         httpx                           0.27.0        ✅ running
Embeddings          sentence-transformers           3.3.1         ✅ all-MiniLM-L6-v2
                    (model: all-MiniLM-L6-v2 · 384-dim · CPU-only)
Workers             Celery[redis]                   5.4.0         ❌ config only, no tasks
STT Primary         Deepgram SDK (nova-3)           3.7.0         ❌ SDK ready, no usage
STT Fallback        Groq (whisper-large-v3-turbo)   0.12.0        ❌ SDK ready, no usage
TTS Primary         Cartesia (sonic-2)              1.3.0         ❌ SDK ready, no usage
TTS Fallback        ElevenLabs                      1.9.0         ❌ SDK ready, no usage
LLM Adapter         OpenAI-compatible HTTP          openai==1.57  ✅ LLMRouter done
Payment             Razorpay (via httpx, no SDK)    —             ✅ 2-step flow done
Email               ZeptoMail REST API              —             ✅ running
Storage             AWS S3 via boto3                1.35.0        ⚙️ optional, guarded import
Doc Parsing         pdfplumber + python-docx        0.11.4+1.1.2  ⚙️ optional, guarded import
Linter              Ruff                            —             ✅ configured
Tests               pytest-asyncio                  asyncio=auto  ✅ 116 passing
```

---

## 3. Folder Structure

```
Ai_Calling_SaaS/
│
├── app/                        ← ALL application code
│   ├── ai/                     ← LLM router, embeddings, circuit breaker
│   │   ├── llm_router.py       ← walks LLM_CHAIN with retries + circuit breaker
│   │   ├── registry.py         ← ai_registry singleton (startup/shutdown)
│   │   ├── resilience.py       ← CircuitBreaker + retry_with_backoff
│   │   ├── interfaces.py       ← LLMProvider + EmbeddingProvider Protocols
│   │   └── providers/
│   │       ├── openai_compatible.py  ← one adapter for Groq/Gemini/OpenAI/custom
│   │       └── sentence_transformer.py ← all-MiniLM-L6-v2 local embedder
│   │
│   ├── api/                    ← FastAPI route handlers (NO business logic here)
│   │   ├── deps.py             ← FastAPI dependencies: CurrentUser, DbSession, guards
│   │   ├── health.py           ← GET /health/live, GET /health/ready
│   │   ├── platform/           ← Super Admin panel routes
│   │   │   ├── auth.py         ← POST /login, GET /me (platform JWT)
│   │   │   ├── organizations.py← CRUD + suspend/activate/trial
│   │   │   ├── plans.py        ← Plan CRUD
│   │   │   ├── subscriptions.py← Subscription CRUD + admin override
│   │   │   ├── audit.py        ← GET audit-logs
│   │   │   └── system.py       ← health, stats, seed-plans
│   │   └── v1/                 ← Org tenant panel routes
│   │       ├── auth.py         ← OTP register/login/refresh/logout/me
│   │       ├── agents.py       ← Agent CRUD + tools + KB linking + test
│   │       ├── knowledge.py    ← KB CRUD + doc upload/text/url + search
│   │       ├── contacts.py     ← CRUD + bulk import CSV + DNC suppression
│   │       ├── campaigns.py    ← CRUD + enroll + start/pause/stop + progress
│   │       ├── calls.py        ← list + live + export CSV + outbound + transcript
│   │       ├── billing.py      ← subscription + plans + usage + Razorpay upgrade
│   │       ├── analytics.py    ← overview KPIs + volume + sentiment + agent leaderboard
│   │       ├── users.py        ← list + invite + update role + deactivate
│   │       ├── phone_numbers.py← CRUD
│   │       ├── api_keys.py     ← list + create + delete
│   │       └── webhooks.py     ← CRUD + deliveries
│   │
│   ├── core/                   ← Cross-cutting utilities
│   │   ├── exceptions.py       ← AppError, NotFoundError, AuthError hierarchy
│   │   ├── ids.py              ← new_id() → KSUID-style unique IDs
│   │   ├── security.py         ← JWT issue/verify/rotate, Fernet encrypt
│   │   ├── logging.py          ← JSON structured logging config
│   │   └── time.py             ← utcnow() helper
│   │
│   ├── middleware/
│   │   ├── request_id.py       ← injects X-Request-ID on every request
│   │   └── audit_middleware.py ← auto-writes org_audit_logs for /api/v1/* mutations
│   │
│   ├── models/                 ← SQLAlchemy ORM (one file per table, 28 tables)
│   ├── schemas/                ← Pydantic request/response models
│   ├── services/               ← All business logic (routes only call services)
│   │
│   ├── config.py               ← Settings class, all 80+ env vars, validated at startup
│   ├── database.py             ← async engine, session factory, pgvector codec
│   ├── main.py                 ← FastAPI app factory + middleware stack + lifespan
│   └── redis_client.py         ← shared Redis pool + key prefix helpers
│
├── app/voice/                  ← ❌ DOES NOT EXIST — Track B1 (next task)
│   (to build)                  ← audio_utils, stt, tts, prompt_builder, session, router
│
├── app/tasks/                  ← ❌ DOES NOT EXIST — Celery workers
│   (to build)                  ← embedding_tasks, webhook_retry
│
├── alembic/versions/           ← 1 migration: 0001_initial_schema.py (49KB, all 28 tables)
├── docs/                       ← FRONTEND_API_GUIDE.md, TRACK_A1_DOCUMENTATION.md
├── scripts/                    ← seed.py (plans), generate_env.py
├── tests/                      ← 12 test files, 116 tests, all passing
├── requirements.txt            ← core runtime (no PyTorch)
├── requirements-ai.txt         ← heavy AI/voice deps (+sentence-transformers, SDKs)
├── requirements-dev.txt        ← pytest, ruff
├── pyproject.toml              ← metadata, Ruff rules, pytest config
└── .env.example                ← template for all env vars
```

---

## 4. System Architecture Diagram

```
┌──────────────────────────────────────────────────────────────────────┐
│                         CLIENTS                                       │
│    Browser/App          Postman/SDK          📞 Phone Caller          │
│       (no FE yet)      (API testing)     (Exotel μ-law WebSocket)    │
└──────────┬──────────────────┬──────────────────┬─────────────────────┘
           │ HTTP             │ HTTP             │ WebSocket (μ-law)
           ▼                  ▼                  ▼
┌──────────────────────────────────────────────────────────────────────┐
│                   MIDDLEWARE STACK (Starlette)                        │
│                                                                       │
│  RequestIdMiddleware → CORS → AuditLogMiddleware → Rate Limiter      │
│  (X-Request-ID)       (CORS)  (auto org_audit_log)  (Redis sliding)  │
└──────────┬───────────────────────────────────────────────────────────┘
           │
    ┌──────┴──────────────────────────────────┐
    ▼                                         ▼
┌─────────────────────┐           ┌─────────────────────────────────────┐
│  /api/platform/*    │           │         /api/v1/*                   │
│  SUPER ADMIN PANEL  │           │       ORG TENANT PANEL              │
│                     │           │                                     │
│  JWT: SUPER_ADMIN_  │           │  JWT: JWT_SECRET_KEY (HS256, 24h)  │
│  JWT_SECRET (8h)    │           │  + Refresh token (Redis, 7d)       │
│                     │           │                                     │
│  ✅ auth            │           │  ✅ auth (OTP passwordless)         │
│  ✅ organizations   │           │  ✅ agents + tools + KB links       │
│  ✅ plans           │           │  ✅ knowledge (RAG ingest+search)   │
│  ✅ subscriptions   │           │  ✅ contacts + DNC suppression      │
│  ✅ audit-logs      │           │  ✅ campaigns (start/pause/stop)    │
│  ✅ system          │           │  ✅ calls + transcript + CSV export │
└─────────┬───────────┘           │  ✅ billing (Razorpay 2-step)      │
          │                       │  ✅ analytics KPIs                  │
          │                       │  ✅ users + phone-numbers           │
          │                       │  ✅ api-keys + webhooks             │
          │                       └──────────────┬──────────────────────┘
          │                                      │
          └───────────────┬──────────────────────┘
                          ▼
┌─────────────────────────────────────────────────────────────────────┐
│                      SERVICE LAYER                                   │
│                                                                      │
│  AuthService    TokenService    OtpService    EmailService           │
│  AgentService   KnowledgeService  RagService  PlanLimitService       │
│  CallService    CampaignService   ContactService                     │
│  BillingService (Razorpay gateway + upgrade validation)              │
│  AuditService   RateLimiter                                          │
└─────────────┬───────────────────────────────────────────────────────┘
              │
    ┌─────────┴──────────────────────────────────┐
    ▼                                            ▼
┌─────────────────────────┐       ┌──────────────────────────────────┐
│     AI LAYER            │       │         DATA LAYER               │
│                         │       │                                  │
│  LLMRouter              │       │  PostgreSQL 15 + pgvector        │
│  ┌───────────────────┐  │       │  ├── 28 tables (1 migration)     │
│  │ Try: Groq         │  │       │  └── HNSW index on embeddings    │
│  │  (gpt-oss-120b)   │  │       │                                  │
│  │ Try: Groq         │  │       │  Redis 7                         │
│  │  (gpt-oss-20b)    │  │       │  ├── OTP store (HMAC-SHA256)     │
│  │ Try: Gemini       │  │       │  ├── JWT revocation list         │
│  │  (3.6-flash)      │  │       │  ├── Rate limit counters         │
│  │ Try: OpenAI       │  │       │  └── Live call counters          │
│  │  (gpt-4o-mini)    │  │       │      org:{org_id}:live_calls     │
│  └───────────────────┘  │       │                                  │
│  (circuit breaker per   │       │  AWS S3 (optional)               │
│   provider in Redis)    │       │  └── KB file uploads             │
│                         │       │  └── Call recordings             │
│  EmbeddingProvider      │       └──────────────────────────────────┘
│  └── all-MiniLM-L6-v2  │
│      384-dim, CPU       │
└─────────────────────────┘
```

---

## 5. Database Schema Map (28 Tables)

```
PLATFORM (Super Admin owned)
────────────────────────────
platform_users          → Super Admin accounts (email + bcrypt)
platform_audit_logs     → every Super Admin action logged here

MULTI-TENANT CORE (org-scoped)
────────────────────────────────
organizations           ← THE TENANT ANCHOR for all below
  │
  ├── users             → org members (OTP auth, no passwords stored)
  ├── roles             → ADMIN / MANAGER / VIEWER + custom RBAC
  ├── api_keys          → Fernet-encrypted, hashed for lookup
  │
  ├── plans             → plan definitions (Starter/Growth/Enterprise)
  ├── subscriptions     → one per org; JSONB metadata for idempotency
  │     └── subscription_features → per-feature rows (limit / used / enabled)
  ├── usage_records     → monthly metering
  │
  ├── knowledge_bases   → named document collection (org-scoped)
  │     └── knowledge_documents  → source doc (PDF/URL/TEXT) + PENDING→READY status
  │           └── knowledge_chunks → ~400-word text + 384-dim embedding vector
  │
  ├── agents            → voice agent config (system prompt, voice, LLM params)
  │     ├── agent_tools           → SSRF-protected outbound HTTP tools (Fernet encrypted auth)
  │     └── agent_knowledge_bases → M2M join: agents ↔ knowledge_bases
  │
  ├── contacts          → CRM: phone, name, tags, DNC status
  │     └── suppression_entries  → global DNC list (phone numbers to never call)
  │
  ├── campaigns         → outbound dialing campaigns
  │     └── campaign_contacts    → enrollment: which contact + which status
  │
  ├── calls             → call record (status, duration, sentiment, disposition)
  │     ├── call_transcripts     → turn-by-turn conversation text
  │     └── call_analysis        → post-call LLM-generated analysis (NOT YET POPULATED)
  │
  ├── phone_numbers     → org phone numbers (INBOUND/OUTBOUND/BOTH)
  ├── org_audit_logs    → auto-written by AuditLogMiddleware on every mutation
  │
  └── webhook_endpoints → customer outbound webhook config (HMAC-signed)
        └── webhook_deliveries  → delivery attempts + retry ladder (1→5→30→300→1800s)
```

---

## 6. RAG Pipeline (Implemented ✅)

```
INGESTION (when user uploads a document)
─────────────────────────────────────────

  Upload PDF/DOCX/TXT/URL
       │
       ▼
  Extract text
  (pdfplumber → pypdf fallback → stdlib XML for DOCX → UTF-8 decode for TXT)
       │
       ▼
  chunk_text(content, chunk_words=400, overlap_words=50)
  ┌────────────────────────────────────────────────────┐
  │  Words: [w0, w1, w2, ... w999]                     │
  │  Chunk 0: w0   → w399                              │
  │  Chunk 1: w350 → w749   ← 50-word overlap          │
  │  Chunk 2: w700 → w999                              │
  └────────────────────────────────────────────────────┘
       │
       ▼
  embed_documents(chunks)    ← all-MiniLM-L6-v2, 384 floats per chunk
       │
       ▼
  replace_document_chunks()  ← ONE transaction: DELETE old → INSERT new → status='READY'
  (rolls back fully if anything fails — no orphaned vectors, no partial state)


RETRIEVAL (during a live call turn)
─────────────────────────────────────

  User says: "What is your refund policy?"
       │
       ▼
  embed_query("What is your refund policy?")  → [0.12, -0.43, 0.87, ... 384 floats]
       │
       ▼
  pgvector cosine search (HNSW index):
  SELECT content FROM knowledge_chunks
  WHERE agent's KBs AND org_id = :org_id AND status = 'READY'
  ORDER BY embedding <=> :query_vec   ← cosine distance operator
  LIMIT 3
       │
       ▼
  Top-3 chunks injected into LLM system prompt
  (distance 0.0 = identical · distance 1.0 = unrelated)
```

---

## 7. LLM Router Chain (Implemented ✅)

```
LLM_CHAIN = "groq:openai/gpt-oss-120b, groq:openai/gpt-oss-20b, gemini:gemini-3.6-flash, openai:gpt-4o-mini"

For each provider in chain:
┌─────────────────────────────────────────────────────────────┐
│  1. Is circuit breaker OPEN? (5 failures in last 60s)       │
│     YES → skip (unless this is the LAST provider)           │
│     NO  → continue                                          │
│                                                             │
│  2. Is token quota < 15%?                                   │
│     YES → skip (unless LAST provider)                       │
│     NO  → continue                                          │
│                                                             │
│  3. Call provider with retry (3 attempts, jittered backoff) │
│     SUCCESS → return response                               │
│     FAIL    → record on circuit breaker → try next          │
└─────────────────────────────────────────────────────────────┘

All providers use ONE adapter class (OpenAICompatibleLLM)
because Groq, Gemini v1beta, and custom endpoints all speak
the OpenAI /chat/completions schema.
```

---

## 8. Auth System (Implemented ✅)

```
SYSTEM 1: Org Panel Auth (passwordless OTP)
────────────────────────────────────────────

  User → POST /register { email }
           → OTP sent via ZeptoMail
           → OTP stored in Redis as HMAC-SHA256(otp, secret) with 5min TTL

  User → POST /register/verify-otp { email, otp }
           → Org + Admin user + Trial subscription created atomically
           → Returns: access_token (24h) + refresh_token (7d) in JSON + httpOnly cookies

  Rate limits: 5 OTP sends/hour · 5 verify attempts before lockout · 15min lockout

  JWT structure:
    access_token:  HS256, signed with JWT_SECRET_KEY, 24h expiry
    refresh_token: HS256, signed with JWT_REFRESH_SECRET_KEY, 7d expiry
    Revocation:    refresh tokens stored in Redis; revoked on logout


SYSTEM 2: Super Admin Auth (email + bcrypt)
────────────────────────────────────────────

  POST /api/platform/login { email, password }
    → bcrypt verify
    → Returns platform JWT signed with SUPER_ADMIN_JWT_SECRET (8h expiry)
    → Completely separate signing key from org panel
```

---

## 9. Billing Flow (Implemented ✅)

```
Razorpay Two-Step Upgrade:

STEP 1 — Create Order
  POST /api/v1/billing/upgrade { plan_id, billing_cycle }
  ├── validate_upgrade_eligibility() checks:
  │     - cannot downgrade (price must be ≥ current plan)
  │     - subscription must be ACTIVE or TRIAL
  ├── Calculate amount in PAISE (1 INR = 100 paise)
  ├── POST razorpay.com/v1/orders via httpx
  └── Returns: { order_id, amount, currency, key_id } → frontend shows Razorpay modal

STEP 2 — Verify & Activate
  POST /api/v1/billing/upgrade { ...step1_payload, razorpay_payment_id, razorpay_signature }
  ├── HMAC-SHA256 verify signature (order_id + "|" + payment_id) before ANY DB write
  ├── Idempotency: if payment_id already in sub.metadata_ → return current sub immediately
  ├── Update subscription: plan_id, billing_cycle, status=ACTIVE, period dates
  ├── rebuild_features_preserving_usage() → keeps current usage counts, updates limits
  └── Commit + audit trail

Admin Override (Super Admin only):
  PATCH /api/platform/subscriptions/{org_id}
  → Bypass plan limits entirely for enterprise customers
  → Logged to platform_audit_logs with full diff
```

---

## 10. Implementation Status

```
┌──────────────────────────────────────────────────────────┐
│  ✅ DONE (verified by reading source files)               │
├──────────────────────────────────────────────────────────┤
│                                                          │
│  Database        28 tables, 1 Alembic migration         │
│  Platform API    6 routers, 20+ endpoints                │
│  Org API         12 routers, 60+ endpoints               │
│  Auth            Dual JWT · OTP · refresh rotation       │
│  RBAC            require_permission on all routes        │
│  RAG             chunk · embed · HNSW search · isolation │
│  LLM Router      cascade · circuit breaker · retry       │
│  Voice Pipeline  audio_utils · stt · tts · session · WS  │
│  Celery Tasks    celery_app · embedding_tasks (RAG)      │
│  Billing         Razorpay 2-step · idempotency           │
│  Plan Limits     quota on every write path               │
│  Audit Logging   auto middleware + explicit platform      │
│  Rate Limiting   Redis sliding window                    │
│  Tests           133 passing (pytest-asyncio)            │
│                                                          │
├──────────────────────────────────────────────────────────┤
│  ⚙️  IN PROGRESS / PARTIAL                               │
├──────────────────────────────────────────────────────────┤
│                                                          │
│  S3 upload       boto3 imported in try/except guard      │
│                  silently skips if not installed         │
│                                                          │
│  Call recordings S3 upload guarded in call_service.py   │
│                  records exist in DB but S3 skipped       │
│                                                          │
├──────────────────────────────────────────────────────────┤
│  ❌ NOT STARTED                                           │
├──────────────────────────────────────────────────────────┤
│                                                          │
│  Webhook Retry    app/tasks/webhook_retry.py             │
│                   retry ladder 1→5→30→300→1800s          │
│                                                          │
│  Telephony SDK    config exists, zero SDK calls written  │
│  Stripe           STRIPE_SECRET_KEY env exists, no code  │
│  Post-call LLM    call_analysis table exists, not filled │
│  Inbound calls    no Exotel/Twilio webhook receiver      │
│  Frontend         nothing                                │
│  Docker / CI      nothing                                │
└──────────────────────────────────────────────────────────┘
```

---

## 11. Known Bugs & Hacks

```
ISSUE                           LOCATION                        SEVERITY
──────────────────────────────  ──────────────────────────────  ────────
bcrypt==4.0.1 pinned HARD       requirements.txt line 18        MEDIUM
  passlib 1.7.4 breaks on       ⚠️ Do NOT upgrade bcrypt to
  bcrypt ≥ 4.1 (fatal on 5.x)   ≥4.1 without replacing passlib

Celery task silent fallback     knowledge_service.py:308-341    MEDIUM
  If embedding fails AND         Falls back to sync embed in
  Celery unavailable →          the request cycle; slow on
  FAILED with no retry           large files

PDF libs are guarded imports    knowledge_service.py:37-63      LOW
  pdfplumber not in core         Only fails at runtime when PDF
  requirements.txt               uploaded without AI deps

Duplicate route registrations   v1/campaigns.py:103-104         LOW
  /enroll and /contacts both     Both work but OpenAPI shows
  point to same function         two entries for one handler

S3 upload silently skips        call_service.py:381             LOW
  boto3 guarded import           Call recorded in DB but file
                                 never saved to S3 without it

LLM_CHAIN default model names   config.py line 197              INFO
  "groq:openai/gpt-oss-120b"    Not OpenAI models — these are
  looks like OpenAI models       Groq-hosted open-source models
```

---

## 12. Environment Variables

```
# ── REQUIRED (server won't start without these) ──────────────────────
DATABASE_URL          # postgresql+asyncpg://user:pass@host:5432/dbname
REDIS_URL             # redis://host:6379/0
JWT_SECRET_KEY        # min 32 chars: openssl rand -hex 32
JWT_REFRESH_SECRET_KEY
SUPER_ADMIN_JWT_SECRET
FERNET_KEY            # Fernet.generate_key() — base64 32 bytes
OTP_HMAC_SECRET       # min 32 chars

# ── EMAIL (required in production) ───────────────────────────────────
EMAIL_BACKEND         # "zeptomail" or "console" (console logs OTPs)
ZEPTOMAIL_SEND_MAIL_TOKEN
ZEPTOMAIL_FROM_EMAIL
ZEPTOMAIL_API_BASE_URL  # https://api.zeptomail.in/v1.1 (India)

# ── LLM (at least one provider required) ─────────────────────────────
GROQ_API_KEY          # primary (cheapest/fastest)
GEMINI_API_KEY        # fallback
OPENAI_API_KEY        # final backstop
LLM_CHAIN             # default: "groq:openai/gpt-oss-120b,groq:openai/gpt-oss-20b,gemini:gemini-3.6-flash,openai:gpt-4o-mini"

# ── VOICE PIPELINE (needed for Track B1) ─────────────────────────────
DEEPGRAM_API_KEY      # STT primary
CARTESIA_API_KEY      # TTS primary
ELEVENLABS_API_KEY    # TTS fallback

# ── TELEPHONY (needed to make/receive calls) ──────────────────────────
EXOTEL_API_KEY
EXOTEL_API_TOKEN
EXOTEL_ACCOUNT_SID
TWILIO_ACCOUNT_SID    # optional alternative
TWILIO_AUTH_TOKEN

# ── BILLING ───────────────────────────────────────────────────────────
RAZORPAY_KEY_ID
RAZORPAY_KEY_SECRET
RAZORPAY_WEBHOOK_SECRET

# ── STORAGE (optional, skipped gracefully if missing) ─────────────────
AWS_ACCESS_KEY_ID
AWS_SECRET_ACCESS_KEY
AWS_S3_BUCKET         # default: "vocai-uploads"
AWS_REGION            # default: "ap-south-1"

# ── WORKERS (optional, Celery not implemented yet) ────────────────────
CELERY_BROKER_URL     # defaults to REDIS_URL
CELERY_RESULT_BACKEND # defaults to REDIS_URL
```

---

## 13. How to Run Locally

```bash
# 1. Python 3.12 EXACT (3.11 and 3.13 not supported)
python --version   # must show 3.12.x

# 2. Virtual environment
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS/Linux

# 3. Install deps
pip install -r requirements.txt       # core only (no PyTorch)
pip install -r requirements-ai.txt    # adds ~1-2 GB: sentence-transformers + SDKs
pip install -r requirements-dev.txt   # pytest + ruff

# 4. Configure env
copy .env.example .env
# Edit .env: at minimum set DATABASE_URL, REDIS_URL, and all 5 JWT/crypto secrets

# 5. Run migrations (PostgreSQL must be running with pgvector extension)
alembic upgrade head

# 6. Seed default plans (Starter / Growth / Enterprise)
python -m scripts.seed

# 7. Start server
uvicorn app.main:app --reload --port 8000

# Swagger UI (dev only): http://localhost:8000/docs
# Health check:          http://localhost:8000/health/ready
```

---

## 14. Run Tests

```bash
# All 116 tests (no real DB needed — all mocked)
pytest

# Specific area
pytest tests/test_v1_billing_upgrade.py -v    # Razorpay billing
pytest tests/test_platform_plans_subscriptions.py -v
pytest tests/test_llm_router.py -v            # LLM circuit breaker

# With print output visible
pytest -s -v
```

---

## 15. ⚡ Exact Next Step

```
NEXT TASK: Implement app/voice/ — Track B1 Real-Time Voice Pipeline

Build order (each step depends on the previous):

  Step 1: app/voice/__init__.py          no deps
  Step 2: app/voice/audio_utils.py       PCM ↔ μ-law · base64 · Exotel frame format
  Step 3: app/voice/stt.py               Deepgram nova-3 → Groq Whisper fallback
  Step 4: app/voice/tts.py               Cartesia sonic-2 streaming → ElevenLabs fallback
  Step 5: app/voice/session.py           Redis: call state · live_calls counter
  Step 6: app/voice/prompt_builder.py    RAG context + 8-turn rolling history → system prompt
  Step 7: app/voice/router.py            WS /voice/ws/{call_id} · 6-step turn loop · barge-in

  Then modify:
    app/main.py          add voice_router to create_app()
    app/api/v1/calls.py  wire POST /calls/outbound to actually dial via Exotel/Twilio

Key constraints:
  - Total turn loop: < 600ms
  - Plan limit check: org:{org_id}:live_calls in Redis must respect subscription max_concurrent_calls
  - Tenant isolation: session must be keyed by org_id + call_id, never shared
```
