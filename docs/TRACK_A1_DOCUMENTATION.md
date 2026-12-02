# Track A1: Super Admin & Organization Management Documentation

## 1. Executive Summary

Track A1 delivers the core administrative backbone for Vocai SaaS. It bridges platform-level control (Super Admin) with tenant-level autonomy (Organization Admin), while strictly enforcing multi-tenant isolation, subscription limit guards, role-based access control (RBAC), and transactional security.

All changes were implemented within existing database models, migrations, and seed configurations. The entire test suite comprises **110 passing tests** with 0 regressions.

---

## 2. Architecture & Design Principles

```
                  ┌──────────────────────────────────────────────┐
                  │                 API Gateway                  │
                  └───────────────┬──────────────┬───────────────┘
                                  │              │
                   /platform/*    │              │   /api/v1/*
                                  ▼              ▼
                    ┌──────────────────┐   ┌───────────────────────────┐
                    │   Super Admin    │   │      Org Tenant Panel     │
                    │ (Platform Token) │   │        (Org Token)        │
                    └────────┬─────────┘   └─────────────┬─────────────┘
                             │                           │
                   Explicit Platform Audit         Middleware Audit
                             │                           │
                             ▼                           ▼
                    ┌──────────────────┐   ┌───────────────────────────┐
                    │  PlatformAudit   │   │        OrgAuditLog        │
                    └──────────────────┘   └───────────────────────────┘
```

1. **Dual-Panel Security Architecture**:
   - **Super Admin (`/platform/*`)**: Authenticated via `PlatformUser` access tokens through `require_super_admin`. Operations write audit logs explicitly via `add_platform_audit()`.
   - **Tenant Panel (`/api/v1/*`)**: Authenticated via `User` access tokens scoped to `organization_id`. Operations are audited transparently via FastAPI middleware reading `request.state.audit_*`.
2. **Tenant Isolation**:
   - Queries strictly filter by `current_user.organization_id` derived from verified JWT claims. Never trust client-supplied tenant identifiers.
3. **Defense-in-Depth Billing Security**:
   - Razorpay secret keys are never returned to the frontend.
   - HMAC-SHA256 signature verification occurs in constant time (`hmac.compare_digest`) **before** database execution.
   - Upgrade idempotency prevents duplicate charges or double subscription state transitions.

---

## 3. Module Breakdown

### Module 1: Super Admin Organizations
- **Route**: `GET /platform/organizations`, `GET /platform/organizations/{id}`
- **State Actions**: `POST /platform/organizations/{id}/suspend`, `POST /platform/organizations/{id}/activate`
- **Features**:
  - Limit/offset pagination encapsulated in `PlatformPage[T]` (`items`, `total`, `limit`, `offset`).
  - Search filtering across organization name, slug, and status.
  - State machine safety: only `ACTIVE` and `TRIAL` orgs can be suspended. Activation restores orgs to their valid state (`TRIAL` if subscription is on trial; `ACTIVE` otherwise).
  - Explicit platform audit trail capturing previous and next status with reason.

### Module 2: Super Admin Plans & Subscriptions
- **Route**: `GET /platform/plans`, `POST /platform/plans`, `PATCH /platform/plans/{id}`
- **Route**: `GET /platform/subscriptions/{org_id}`, `PATCH /platform/subscriptions/{org_id}`
- **Features**:
  - Soft-deactivation of plans via `is_active=False` (hard deletes forbidden to preserve billing audit history).
  - Synchronized subscriber updates via `apply_to_existing=True` query flag.
  - Granular administrative override of quotas (`max_agents`, `max_contacts`, etc.), feature flags, billing cycles, and period dates with old-vs-new diffs recorded in platform audit logs.

### Module 3: Super Admin Platform Audit Logs
- **Route**: `GET /platform/audit-logs`
- **Features**:
  - Filterable by `action`, `platform_user_id`, and timestamp ranges (`created_after`, `created_before`).
  - Unified router registration connecting `auth`, `system`, `organizations`, `plans`, `subscriptions`, and `audit` under `/platform`.

### Module 4: Organization Team Management
- **Route**: `GET /api/v1/users`, `POST /api/v1/users/invite`, `PATCH /api/v1/users/{user_id}`, `DELETE /api/v1/users/{user_id}`
- **Features**:
  - Passwordless user invitations: generates single-use reset/setup token and dispatches email via `EmailService.send_password_reset()`.
  - Soft-delete semantics: `DELETE` transitions user status to `DISABLED`.
  - Critical safety guards:
    - Rejects self-demotion or self-deactivation.
    - Rejects demotion or deletion of the last remaining Admin in an organization.

### Module 5: Organization Phone Numbers
- **Route**: `GET /api/v1/phone-numbers`, `POST /api/v1/phone-numbers`, `PATCH /api/v1/phone-numbers/{id}`, `DELETE /api/v1/phone-numbers/{id}`
- **Features**:
  - Strict E.164 format enforcement (`^\+[1-9]\d{7,14}$`).
  - Agent ownership verification ensuring attached `agent_id` belongs to the caller's organization.
  - Campaign deletion guard: blocks deletion if phone number is associated with `RUNNING`, `SCHEDULED`, or `PAUSED` campaigns.

### Module 6: Billing Upgrade & Webhook Entitlement Guard
- **Route**: `POST /api/v1/billing/upgrade`, `POST /api/v1/billing/upgrade/verify`
- **Guard Route**: `POST /api/v1/webhooks`
- **Features**:
  - Webhooks route guarded by `PlanLimitService`: checks subscription status (blocks expired trials and cancelled accounts) and verifies `webhooks` feature entitlement before secret generation or DB writes.
  - Step 1 (Order Creation): computes amount in paise (`int(price * 100)`), initiates order via `PaymentGateway.create_order()`, and returns public `RAZORPAY_KEY_ID`.
  - Step 2 (Verification & Activation): validates HMAC-SHA256 signature using `hmac.compare_digest` before any DB mutation.
  - Upgrading reconstructs feature quotas while preserving existing `used_value` consumption.
  - Same-plan and downgrade attempts are rejected (HTTP 409).
  - Idempotency guard: matching `razorpay_payment_id` returns existing active subscription immediately without duplicate side-effects.

---

## 4. API Endpoints Reference Matrix

| Method | Endpoint | Authorization | Success | Errors | Description |
|---|---|---|---|---|---|
| `GET` | `/platform/organizations` | Super Admin | 200 | 401, 403 | List organizations with pagination & search |
| `GET` | `/platform/organizations/{id}` | Super Admin | 200 | 401, 403, 404 | Retrieve detailed organization metrics |
| `POST` | `/platform/organizations/{id}/suspend` | Super Admin | 200 | 400, 401, 403, 404, 409 | Suspend active organization |
| `POST` | `/platform/organizations/{id}/activate` | Super Admin | 200 | 400, 401, 403, 404, 409 | Re-activate suspended organization |
| `GET` | `/platform/plans` | Super Admin | 200 | 401, 403 | List all subscription plans |
| `POST` | `/platform/plans` | Super Admin | 201 | 400, 401, 403, 409 | Create new subscription plan |
| `PATCH` | `/platform/plans/{id}` | Super Admin | 200 | 400, 401, 403, 404 | Update plan; optional subscriber sync |
| `GET` | `/platform/subscriptions/{org_id}` | Super Admin | 200 | 401, 403, 404 | View org subscription & quotas |
| `PATCH` | `/platform/subscriptions/{org_id}` | Super Admin | 200 | 400, 401, 403, 404 | Administrative quota override |
| `GET` | `/platform/audit-logs` | Super Admin | 200 | 401, 403 | Filter platform audit logs |
| `GET` | `/api/v1/users` | `users:read` | 200 | 401, 403 | List team members |
| `POST` | `/api/v1/users/invite` | Org Admin | 201 | 400, 401, 403, 404, 409 | Invite new team member via email |
| `PATCH` | `/api/v1/users/{id}` | Org Admin | 200 | 400, 401, 403, 404 | Update member role/status |
| `DELETE` | `/api/v1/users/{id}` | Org Admin | 204 | 401, 403, 404 | Soft-deactivate member to DISABLED |
| `GET` | `/api/v1/phone-numbers` | `phone_numbers:read` | 200 | 401, 403 | List org phone numbers |
| `POST` | `/api/v1/phone-numbers` | `phone_numbers:write` | 201 | 400, 401, 403, 404, 409 | Register E.164 phone number |
| `PATCH` | `/api/v1/phone-numbers/{id}` | `phone_numbers:write` | 200 | 400, 401, 403, 404 | Update routing or agent binding |
| `DELETE` | `/api/v1/phone-numbers/{id}` | `phone_numbers:write` | 204 | 401, 403, 404, 409 | Delete unassigned phone number |
| `POST` | `/api/v1/webhooks` | `webhooks:write` | 201 | 400, 401, 403 | Register webhook (Plan Guarded) |
| `POST` | `/api/v1/billing/upgrade` | Org Admin | 200 | 400, 401, 403, 404, 409 | Step 1 Create Order / Step 2 Verify |
| `POST` | `/api/v1/billing/upgrade/verify` | Org Admin | 200 | 400, 401, 403, 404, 409 | Step 2 Explicit verification route |

---

## 5. Audit Logging Coverage

```
Route Trigger                             Mechanism                Captured Payload
────────────────────────────────────────────────────────────────────────────────────────────
POST /platform/organizations/{id}/suspend Explicit (add_platform_audit) {status: {old, new}, reason}
POST /platform/organizations/{id}/activate Explicit (add_platform_audit) {status: {old, new}, restored}
POST /platform/plans                      Explicit (add_platform_audit) {name, price_monthly, limits}
PATCH /platform/plans/{id}               Explicit (add_platform_audit) {diffs, synced_subscribers}
PATCH /platform/subscriptions/{org_id}   Explicit (add_platform_audit) {old_limits, new_limits, notes}
POST /api/v1/users/invite                Middleware (request.state)    {email, role, invited_id}
PATCH /api/v1/users/{id}                 Middleware (request.state)    {field: {old, new}}
DELETE /api/v1/users/{id}                Middleware (request.state)    {status: {old: ACTIVE, new: DISABLED}}
POST /api/v1/phone-numbers               Middleware (request.state)    {number, provider, agent_id}
PATCH /api/v1/phone-numbers/{id}         Middleware (request.state)    {field: {old, new}}
DELETE /api/v1/phone-numbers/{id}        Middleware (request.state)    {deleted_number_id}
POST /api/v1/webhooks                    Middleware (request.state)    {url, events}
POST /api/v1/billing/upgrade             Middleware (request.state)    {plan_id: {old, new}, cycle: {old, new}}
```

---

## 6. Test Suite & Verification Results

All tests execute via `pytest` with Python 3.12:

```bash
platform win32 -- Python 3.12.10, pytest-9.1.1, pluggy-1.6.0
rootdir: G:\Ai_Calling_SaaS
configfile: pyproject.toml
testpaths: tests

============================= 110 passed in 3.39s =============================
```

### Breakdown by Test Suite
- `tests/test_platform_organizations.py`: **13 passed**
- `tests/test_platform_plans_subscriptions.py`: **17 passed**
- `tests/test_platform_audit.py`: **5 passed**
- `tests/test_v1_users.py`: **17 passed**
- `tests/test_v1_phone_numbers.py`: **13 passed**
- `tests/test_v1_billing_upgrade.py`: **14 passed**
- Core / Base Tests (`test_security`, `test_ids`, `test_api_schemas`, `test_audit_naming`, `test_llm_router`): **31 passed**
