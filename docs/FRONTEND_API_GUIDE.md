# Vocai API Developer Guide: Frontend & Mobile Integration

This document is the complete reference for frontend and mobile engineers integrating with the Vocai backend API (`/api/v1`).

---

## 1. Global Conventions & Architecture

### Base URL
```
Development: http://localhost:8000/api/v1
Production:  https://your-domain.com/api/v1
```

### Authentication Scheme (Dual Support: Cookies & Bearer Tokens)
The backend supports **both** single-page web applications (via `httpOnly` secure cookies) and mobile/native/CLI clients (via `Authorization: Bearer <token>`):
1. **Web Apps (Recommended)**: Set `credentials: "include"` (fetch) or `withCredentials: true` (axios). 
   - When you log in or register, the server automatically issues `access_token` and `refresh_token` as secure `httpOnly` cookies.
   - Subsequent requests will automatically pass these cookies.
2. **Mobile / Native Clients**: 
   - Auth endpoints also return `{ access_token, refresh_token, expires_in }` in the JSON body.
   - Include the header: `Authorization: Bearer <access_token>`.

### Error Response Format
All errors return a standardized JSON envelope:
```json
{
  "error": {
    "code": "FEATURE_NOT_ENABLED",
    "message": "'webhooks' is not available on your current plan. Please upgrade to access this feature.",
    "details": {},
    "request_id": "req_01h7..."
  }
}
```
Common HTTP Status Codes:
- `400 Bad Request`: Validation failure or business logic error.
- `401 Unauthorized`: Token missing, expired, or invalidated.
- `403 Forbidden`: Role permission missing, plan feature not enabled, or trial expired.
- `404 Not Found`: Resource does not exist in the tenant's organization.
- `409 Conflict`: Unique constraint violation (e.g. duplicate email, phone number) or downgrade blocker.
- `429 Too Many Requests`: Rate limit exceeded (100 req/min for auth; 1000 req/min for API).

### Subscription Warning Header
If an organization is in `PAST_DUE` grace period status, responses will include the HTTP header:
```http
X-Subscription-Warning: Your subscription payment is past due. Please update your billing information...
```
*Frontend Tip: Inspect response headers and show a global warning banner if this header is present.*

---

## 2. API Endpoints by Domain

---

### A. Authentication (`/api/v1/auth`)

Passwordless OTP-based authentication via Email.

| Method | Endpoint | Description | Request Body | Response Body |
|---|---|---|---|---|
| `POST` | `/auth/register` | Start registration (sends 6-digit OTP) | `{ organization_name, full_name, email }` | `{ message, expires_in_seconds, resend_after_seconds }` |
| `POST` | `/auth/register/verify-otp` | Verify OTP & create organization | `{ email, otp }` | `{ tokens: { access_token, refresh_token }, user }` |
| `POST` | `/auth/login/request-otp` | Request login OTP | `{ email }` | `{ message, expires_in_seconds, resend_after_seconds }` |
| `POST` | `/auth/login/verify-otp` | Verify login OTP & sign in | `{ email, otp }` | `{ tokens: { access_token, refresh_token }, user }` |
| `POST` | `/auth/refresh` | Rotate access token | `{ refresh_token?: string }` (or cookie) | `{ access_token, refresh_token, expires_in }` |
| `POST` | `/auth/logout` | Revoke session & clear cookies | `{ refresh_token?: string }` | `204 No Content` |
| `GET` | `/auth/me` | Fetch currently logged in user | None | User profile object |

---

### B. Team & User Management (`/api/v1/users`)

Manage organization members, roles, and invitations.

| Method | Endpoint | Description | Query / Body | Response |
|---|---|---|---|---|
| `GET` | `/users` | List all members in org | None | `Array<UserResponse>` |
| `POST` | `/users/invite` | Invite user via setup email | `{ email, full_name, role_name }` | `201 Created: UserResponse` |
| `PATCH` | `/users/{id}` | Update member name or role | `{ full_name?, role_name?, status? }` | `UserResponse` |
| `DELETE` | `/users/{id}` | Deactivate user (to DISABLED) | None | `204 No Content` |

*Rules:*
- Roles: `ADMIN`, `MEMBER`, `ANALYST`.
- Admin cannot self-demote or deactivate themselves.
- Cannot delete/demote the last Admin of an organization.

---

### C. Voice AI Agents (`/api/v1/agents`)

Configure conversational AI agents, LLM models, prompts, tools, and voices.

| Method | Endpoint | Description | Query / Body | Response |
|---|---|---|---|---|
| `GET` | `/agents` | List agents (paginated) | `?status=ACTIVE&search=Sales&page=1&page_size=20` | `{ items: Agent[], total, page, page_size }` |
| `POST` | `/agents` | Create a new AI agent | `{ name, language, prompt, voice_id, llm_model, ... }` | `201 Created: Agent` |
| `GET` | `/agents/{id}` | Get agent details & tools | None | `AgentDetail` |
| `PUT` | `/agents/{id}` | Update agent configuration | `{ name?, prompt?, voice_id?, ... }` | `AgentDetail` |
| `DELETE` | `/agents/{id}` | Soft-delete an agent | None | `204 No Content` |
| `POST` | `/agents/{id}/test` | Test prompt/conversation in sandbox | `{ message: string, history?: [] }` | `{ reply: string, usage: {} }` |
| `POST` | `/agents/{id}/tools` | Attach tool/function calling | `{ tool_type, name, description, config }` | `AgentToolResponse` |
| `DELETE` | `/agents/{id}/tools/{tool_id}` | Remove attached tool | None | `204 No Content` |

---

### D. Knowledge Base & RAG (`/api/v1/knowledge`)

Manage vector search knowledge bases for retrieval-augmented generation.

| Method | Endpoint | Description | Payload | Response |
|---|---|---|---|---|
| `GET` | `/knowledge` | List knowledge bases | None | `Array<KnowledgeBase>` |
| `POST` | `/knowledge` | Create knowledge base | `{ name, description? }` | `201 Created: KnowledgeBase` |
| `GET` | `/knowledge/{id}` | Get details & stats | None | `KnowledgeBase` |
| `PUT` | `/knowledge/{id}` | Update name/description | `{ name?, description? }` | `KnowledgeBase` |
| `DELETE` | `/knowledge/{id}` | Delete knowledge base | None | `204 No Content` |
| `GET` | `/knowledge/{id}/documents` | List uploaded docs | None | `Array<Document>` |
| `POST` | `/knowledge/{id}/documents` | Upload PDF, DOCX, TXT, CSV | `FormData: file, title?` | `201 Created: Document` |
| `POST` | `/knowledge/{id}/documents/text` | Ingest raw text or FAQ | `{ title, content }` | `201 Created: Document` |
| `POST` | `/knowledge/{id}/documents/url` | Ingest website URL content | `{ url, title? }` | `201 Created: Document` |
| `DELETE` | `/knowledge/{id}/documents/{doc_id}` | Delete document | None | `204 No Content` |
| `GET` | `/knowledge/{id}/documents/{doc_id}/chunks` | Inspect indexed vector chunks | None | `Array<Chunk>` |
| `POST` | `/knowledge/search` | Test semantic vector search | `{ query, knowledge_base_id?, top_k? }` | `{ results: Array<{ text, score }> }` |

---

### E. Contacts & Suppression (DNC) (`/api/v1/contacts`)

Upload leads, manage contact lists, and enforce Do-Not-Call (DNC) rules.

| Method | Endpoint | Description | Payload | Response |
|---|---|---|---|---|
| `GET` | `/contacts` | List contacts with search/filter | `?search=987&tag=VIP&campaign_id=&status=&page=1&page_size=20` | `{ items: Contact[], total, page, page_size }` |
| `POST` | `/contacts` | Create a single contact | `{ phone_number, name?, email?, company?, tags?: [] }` | `201 Created: Contact` |
| `GET` | `/contacts/{id}` | Get contact details | None | `Contact` |
| `PUT` | `/contacts/{id}` | Update contact details | `{ name?, email?, company?, tags?: [] }` | `Contact` |
| `DELETE` | `/contacts/{id}` | Soft-delete contact | None | `204 No Content` |
| `POST` | `/contacts/import-csv` | Upload CSV for bulk import | `FormData: file (.csv), default_tags?` | `{ total_received, imported_count, updated_count, skipped_dnc_count, errors }` |
| `POST` | `/contacts/import` | Bulk import via JSON or multipart | JSON `{ contacts: [...] }` or CSV | Same as above |
| `GET` | `/contacts/suppression/list` | List DNC blocked numbers | `?page=1&page_size=50` | `Array<SuppressionEntry>` |
| `POST` | `/contacts/suppression` | Add number to DNC list | `{ phone_number, reason? }` | `201 Created: SuppressionEntry` |
| `DELETE` | `/contacts/suppression/{phone}` | Remove number from DNC | None | `204 No Content` |

---

### F. Outbound Calling Campaigns (`/api/v1/campaigns`)

Manage automated bulk calling campaigns, scheduling, and execution.

| Method | Endpoint | Description | Payload | Response |
|---|---|---|---|---|
| `GET` | `/campaigns` | List campaigns | `?status=RUNNING&page=1&page_size=20` | `{ items: Campaign[], total, page, page_size }` |
| `POST` | `/campaigns` | Create campaign | `{ name, agent_id, phone_number_id, concurrency_limit, retry_config, ... }` | `201 Created: Campaign` |
| `GET` | `/campaigns/{id}` | Get campaign config | None | `Campaign` |
| `PUT` | `/campaigns/{id}` | Update campaign | `{ name?, concurrency_limit?, ... }` | `Campaign` |
| `DELETE` | `/campaigns/{id}` | Delete campaign | None | `204 No Content` |
| `POST` | `/campaigns/{id}/enroll` | Enroll contacts into campaign | `{ contact_ids?: string[], tags?: string[] }` | `{ enrolled_count: number }` |
| `POST` | `/campaigns/{id}/start` | Start / resume campaign dialing | None | `Campaign (status: RUNNING)` |
| `POST` | `/campaigns/{id}/pause` | Pause campaign dialing | None | `Campaign (status: PAUSED)` |
| `POST` | `/campaigns/{id}/stop` | Permanently terminate campaign | None | `Campaign (status: COMPLETED)` |
| `GET` | `/campaigns/{id}/progress` | Real-time dialing metrics | None | `{ total, queued, calling, completed, failed, answered_rate }` |
| `GET` | `/campaigns/{id}/contacts` | List contacts with call status | `?status=CALLING&page=1&page_size=50` | `Array<CampaignContact>` |

---

### G. Calls & Recordings (`/api/v1/calls`)

Call logs, real-time live calls, audio playback, and manual dialing.

| Method | Endpoint | Description | Payload | Response |
|---|---|---|---|---|
| `GET` | `/calls` | Paginated call history | `?agent_id=&campaign_id=&status=&direction=&sentiment=&date_from=&date_to=&page=1` | `{ items: Call[], total, page, page_size }` |
| `GET` | `/calls/live` | Live ongoing calls & concurrency | None | `{ active_calls_count, max_concurrent, active_calls: [...] }` |
| `POST` | `/calls/outbound` | Trigger single outbound call | `{ agent_id, phone_number_id, to_number, customer_name? }` | `201 Created: CallDetail` |
| `GET` | `/calls/{id}` | Full call transcript & summary | None | `CallDetail` |
| `GET` | `/calls/{id}/recording` | Play/download call audio | None | `307 Redirect` to S3 presigned audio URL |
| `GET` | `/calls/export` | Download call history as CSV | Same filters as `GET /calls` | Direct CSV file download |

---

### H. Analytics & Dashboard KPIs (`/api/v1/analytics`)

Analytics endpoints for dashboards, charts, and agent leaderboards.

| Method | Endpoint | Description | Query Params | Response |
|---|---|---|---|---|
| `GET` | `/analytics/overview` | High-level KPI cards | None | `{ total_calls, completed_calls, total_minutes, avg_duration_seconds, active_agents, success_rate }` |
| `GET` | `/analytics/calls` | Call volume chart time-series | `?days=7` (1–90) | `{ points: Array<{ date, total_calls, completed_calls, minutes }> }` |
| `GET` | `/analytics/sentiment` | Sentiment & disposition breakdown | `?days=30` (1–365) | `{ sentiment_counts: { POSITIVE, NEUTRAL, NEGATIVE }, dispositions: { ... } }` |
| `GET` | `/analytics/agents` | Agent performance leaderboard | `?days=30` (1–365) | `Array<{ agent_id, name, total_calls, avg_duration, positive_sentiment_pct }>` |

---

### I. Phone Numbers (`/api/v1/phone-numbers`)

Manage inbound/outbound telephony numbers and default agent routing.

| Method | Endpoint | Description | Payload | Response |
|---|---|---|---|---|
| `GET` | `/phone-numbers` | List registered phone numbers | None | `Array<PhoneNumber>` |
| `POST` | `/phone-numbers` | Register new E.164 phone number | `{ number, provider, agent_id?, direction? }` | `201 Created: PhoneNumber` |
| `PATCH` | `/phone-numbers/{id}` | Update routing agent or status | `{ agent_id?, direction?, is_active? }` | `PhoneNumber` |
| `DELETE` | `/phone-numbers/{id}` | Delete phone number | None | `204 No Content` |

*Notes:*
- `number` must be valid E.164 (e.g. `+919876543210`).
- Cannot delete a number attached to active/running campaigns.

---

### J. Subscriptions & Billing Upgrade (`/api/v1/billing`)

Manage plan tiers, usage records, and Razorpay checkout upgrades.

| Method | Endpoint | Description | Payload | Response |
|---|---|---|---|---|
| `GET` | `/billing/subscription` | Current subscription & feature quotas | None | `{ plan_id, plan_name, status, billing_cycle, current_period_end, features: [...] }` |
| `GET` | `/billing/plans` | Public plans catalogue | None | `Array<Plan>` |
| `GET` | `/billing/usage` | Monthly usage & minute records | None | `Array<UsageRecord>` |
| `POST` | `/billing/upgrade` | **Step 1:** Create Razorpay Order | `{ plan_id, billing_cycle: "MONTHLY" \| "YEARLY" }` | `{ order_id, amount, currency, key_id, plan_id, plan_name, billing_cycle }` |
| `POST` | `/billing/upgrade` | **Step 2:** Verify & Activate | `{ plan_id, billing_cycle, razorpay_order_id, razorpay_payment_id, razorpay_signature }` | `SubscriptionResponse (status: ACTIVE)` |
| `POST` | `/billing/upgrade/verify` | **Step 2 (Explicit):** Verify & Activate | Same as above | `SubscriptionResponse (status: ACTIVE)` |

#### Frontend Razorpay Checkout Flow:
```javascript
// Step 1: Request order from Vocai API
const order = await api.post('/api/v1/billing/upgrade', {
  plan_id: selectedPlanId,
  billing_cycle: 'MONTHLY'
});

// Step 2: Open Razorpay Modal using public key_id returned by server
const rzp = new window.Razorpay({
  key: order.key_id,
  amount: order.amount,
  currency: order.currency,
  name: "Vocai AI",
  description: `Upgrade to ${order.plan_name}`,
  order_id: order.order_id,
  handler: async function (response) {
    // Step 3: Complete verification on server
    const activatedSub = await api.post('/api/v1/billing/upgrade', {
      plan_id: order.plan_id,
      billing_cycle: order.billing_cycle,
      razorpay_order_id: response.razorpay_order_id,
      razorpay_payment_id: response.razorpay_payment_id,
      razorpay_signature: response.razorpay_signature
    });
    alert('Subscription upgraded successfully!');
  }
});
rzp.open();
```

---

### K. Webhook Endpoints (`/api/v1/webhooks`)

Register external webhook receivers for call event streaming.

| Method | Endpoint | Description | Payload | Response |
|---|---|---|---|---|
| `GET` | `/webhooks` | List registered webhooks | None | `Array<WebhookEndpoint>` |
| `POST` | `/webhooks` | Register webhook endpoint | `{ url, events: ["call.completed", "call.started"] }` | `201 Created: WebhookEndpoint` |
| `PUT` | `/webhooks/{id}` | Update URL, events or active status | `{ url?, events?, is_active? }` | `WebhookEndpoint` |
| `DELETE` | `/webhooks/{id}` | Delete webhook | None | `204 No Content` |
| `GET` | `/webhooks/{id}/deliveries` | List past delivery logs & statuses | None | `Array<WebhookDelivery>` |

*Requirement: Requires active plan with `webhooks` feature enabled.*

---

### L. Developer API Keys (`/api/v1/api-keys`)

Manage server-to-server API keys for programmatic access.

| Method | Endpoint | Description | Payload | Response |
|---|---|---|---|---|
| `GET` | `/api-keys` | List active API keys | None | `Array<ApiKey>` |
| `POST` | `/api-keys` | Generate new API key | `{ name, scopes?: [], expires_in_days? }` | `201 Created: { id, name, secret_key, key_prefix }` |
| `DELETE` | `/api-keys/{id}` | Revoke API key | None | `204 No Content` |

*Security: The full `secret_key` (`vocai_live_...`) is returned ONLY once during creation.*
