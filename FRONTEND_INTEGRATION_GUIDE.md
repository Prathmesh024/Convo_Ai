# VocAI SaaS — Frontend Developer Integration Guide 🚀

Welcome to the **VocAI Backend Integration Guide**. This document contains everything you need to connect your frontend application (Next.js / React / Vue / Mobile) to the VocAI backend API and real-time voice infrastructure.

---

## 1. Quick Start & Local Setup

### Prerequisites
- Python 3.12+ (or 3.11+)
- Docker & Docker Compose (for PostgreSQL + pgvector and Redis)
- Git

### Running Backend Locally
1. **Clone or Extract the Project Bundle**:
   ```bash
   cd vocai-saas
   ```

2. **Create Python Virtual Environment & Install Dependencies**:
   ```bash
   python -m venv .venv
   # Windows:
   .venv\Scripts\activate
   # Linux/macOS:
   source .venv/bin/activate

   pip install -r requirements.txt
   ```

3. **Configure Environment Variables**:
   Copy the example environment file:
   ```bash
   cp .env.example .env
   ```
   *(Note: Fill in standard local database connection strings or provider keys if testing real calls. For API testing, local Docker databases are sufficient).*

4. **Start PostgreSQL & Redis with Docker**:
   ```bash
   docker compose -f infra/docker-compose.yml up -d
   ```

5. **Run Database Migrations & Seeds**:
   ```bash
   alembic upgrade head
   python scripts/seed.py
   ```

6. **Start the API Server**:
   ```bash
   uvicorn app.main:app --reload --port 8000
   ```

### Live Interactive API Documentation
Once running:
- **Interactive Swagger UI**: [http://localhost:8000/docs](http://localhost:8000/docs)
- **ReDoc UI**: [http://localhost:8000/redoc](http://localhost:8000/redoc)
- **Raw OpenAPI Schema**: [http://localhost:8000/openapi.json](http://localhost:8000/openapi.json) (or use the pre-generated `openapi.json` in the root folder)

---

## 2. Generate TypeScript API Client & Types

Because `openapi.json` is included in this bundle and served at `/openapi.json`, you can auto-generate 100% type-safe fetch clients and TypeScript types:

### Option A: Using `openapi-typescript` (Recommended for React/Next.js)
```bash
npx openapi-typescript ./openapi.json -o ./src/types/api.ts
```

### Option B: Using `@hey-api/openapi-ts` (Generates client methods + types)
```bash
npx @hey-api/openapi-ts -i ./openapi.json -o ./src/api/client -c @hey-api/client-fetch
```

---

## 3. Authentication & Tenant Architecture

VocAI uses JWT Bearer Tokens with multi-tenant workspace isolation.

### Base URL:
`http://localhost:8000/api/v1`

### Required Headers:
For all protected endpoints, attach the Authorization header:
```http
Authorization: Bearer <access_token>
Content-Type: application/json
```

### Auth Endpoints:
| Method | Endpoint | Description |
|---|---|---|
| `POST` | `/auth/signup` | Register new user + creates organization |
| `POST` | `/auth/login` | Login with email & password, returns JWT access & refresh tokens |
| `POST` | `/auth/refresh` | Exchange refresh token for fresh access token |
| `POST` | `/auth/otp/send` | Request email OTP for passwordless login / verification |
| `POST` | `/auth/otp/verify` | Verify OTP and authenticate |
| `GET` | `/users/me` | Fetch current user profile, role, and organization info |

---

## 4. Key Frontend Modules & Endpoints

### 4.1. Voice AI Agents (`/api/v1/agents`)
Manage AI Agent personas, prompts, voice selections, and tool calling.
- `GET /agents` — List organization's AI agents.
- `POST /agents` — Create an agent.
  - Fields: `name`, `system_prompt`, `greeting` (initial speech), `voice_provider` (e.g. `cartesia`, `elevenlabs`, `deepgram`), `voice_id`, `language` (e.g. `en-US`, `en-IN`, `hi-IN`), `temperature`, `speaking_speed`.
- `GET /agents/{id}` — Get single agent details and attached tools.
- `PUT /agents/{id}` — Update agent configuration.
- `DELETE /agents/{id}` — Archive/delete agent.
- `POST /agents/{id}/tools` — Attach custom webhook function/tool for agent to invoke during calls.

### 4.2. In-App WebRTC Voice Calling (ZEGOCLOUD)
For in-browser / in-app live calling without a physical SIM or phone number:
- **Endpoint**: `POST /api/v1/calls/zego/token`
- **Request Body**:
  ```json
  {
    "room_id": "room_call_123",
    "user_id": "user_456",
    "effective_time_sec": 3600
  }
  ```
- **Response**:
  ```json
  {
    "token": "04AAAAAA...",
    "app_id": 123456789,
    "room_id": "room_call_123",
    "user_id": "user_456",
    "expires_in_seconds": 3600
  }
  ```
- **Frontend Integration**: Pass `token`, `app_id`, and `room_id` directly to ZEGOCLOUD Express WebRTC SDK (`ZegoExpressEngine.loginRoom`).

### 4.3. PSTN Telephony & Outbound Calls (`/api/v1/calls`)
- `POST /calls/outbound` — Trigger an outbound call to a mobile/landline number.
  ```json
  {
    "agent_id": "cuid_agent_xyz",
    "to_number": "+919876543210",
    "from_number_id": "cuid_phone_xyz"
  }
  ```
- `GET /calls` — Paginated call history with filters:
  - Query params: `page`, `page_size`, `agent_id`, `campaign_id`, `status` (`QUEUED`, `RINGING`, `IN_PROGRESS`, `COMPLETED`, `FAILED`), `direction` (`INBOUND`, `OUTBOUND`), `sentiment` (`POSITIVE`, `NEUTRAL`, `NEGATIVE`).
- `GET /calls/{id}` — Full call report including:
  - Call status, duration, start/end timestamps.
  - Structured transcript turns (Caller vs Agent speech).
  - Post-call AI summary, sentiment score, and action items.
- `GET /calls/{id}/recording` — Redirects directly to signed S3 URL for audio playback (`<audio controls src="...">`).
- `GET /calls/live` — Returns currently active concurrent calls for real-time live monitor dashboard.

### 4.4. Knowledge Base & RAG (`/api/v1/knowledge-bases`)
- `GET /knowledge-bases` — List knowledge bases.
- `POST /knowledge-bases` — Create new knowledge base.
- `POST /knowledge-bases/{id}/documents` — Upload documents (PDF, TXT, FAQ, URL) to automatically chunk and embed with pgvector.
- Link knowledge bases to agents via `agent.knowledge_base_ids`.

### 4.5. Outbound Campaigns & Contact Lists
- `GET /contacts` & `POST /contacts` — Manage contacts, tags, and suppression lists.
- `POST /contacts/bulk` — Bulk CSV/JSON import of contact lists.
- `GET /campaigns` & `POST /campaigns` — Create broadcast or cold-calling campaigns.
- `POST /campaigns/{id}/start` & `POST /campaigns/{id}/pause` — Start or halt dialing execution.

### 4.6. Analytics & Billing
- `GET /analytics/dashboard` — High-level KPI cards: total call minutes, total calls, avg duration, sentiment distribution.
- `GET /billing/subscription` — Current organization subscription plan, features, and active quota.
- `GET /billing/usage` — Usage meters (minutes consumed vs monthly allocation).

---

## 5. Telephony & WebSocket Streaming Architecture

The platform supports ultra-low latency voice streaming through:
- **WebSocket Route**: `/voice/ws/{call_id}`
- **Telephony Carriers**: Exotel, Twilio, Plivo, Zego
- **Micro-Chunking & Sentence Streaming**: The LLM streams micro-tokens, which are immediately passed to Cartesia / Deepgram TTS to produce real-time PCM audio playback with under 600ms latency.

---

## 6. Support & Questions
If you have any questions about payload formats or need extra endpoints, refer to the complete `openapi.json` file in this directory or test the interactive endpoints at `http://localhost:8000/docs`.
