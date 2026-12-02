# Quota & Add-ons Data Model Architecture

This document defines the schema architecture for live call metering, minute quotas, add-on purchases, and balance accounting in Vocai.

---

## 1. Entity Relationship Diagram (Text)

```text
+-----------------------+
|         Plan          | (Platform-level)
|-----------------------|
| id                    |
| name                  |
| max_minutes_per_month |
| max_concurrent_calls  |
| max_call_duration_sec | <--- Bounded grace upper-limit (e.g. 360s = 6m)
+-----------+-----------+
            |
            | 1:N
            v
+-----------------------+              +-----------------------+
|     Subscription      |              |      MinutePack       | (Platform-level)
|-----------------------|              |-----------------------|
| id                    |              | id                    |
| organization_id (1:1) |              | name                  |
| plan_id               |              | minutes               |
| status                |              | price_paise           |
+-----------+-----------+              | validity_days         |
            |                          +-----------+-----------+
            |                                      |
            |                                      | 1:N
            |                                      v
            |                      +-------------------------------+
            |                      |     MinutePackTransaction     | (Tenant-owned)
            |                      |-------------------------------|
            |                      | id                            |
            |                      | organization_id               |
            |                      | minute_pack_id                |
            |                      | provider ('razorpay')         |
            |                      | provider_order_id (UNIQUE)    |
            |                      | provider_payment_id (UNIQUE)  |
            |                      | idempotency_key (UNIQUE)      |
            |                      | status (CREATED/PAID/FAILED)  |
            |                      +---------------+---------------+
            |                                      |
            |                                      | 1:1 on PAID
            |                                      v
            |                      +-------------------------------+
            |                      |          MinuteGrant          | (Tenant-owned)
            |                      |-------------------------------|
            |                      | id                            |
            |                      | organization_id               |
            |                      | source (ADDON/ADMIN/PROMO)    |
            |                      | minute_pack_transaction_id    |
            |                      | seconds_granted               |
            |                      | seconds_used (0 -> granted)   |
            |                      | expires_at (nullable)         |
            |                      | status (ACTIVE/EXHAUSTED/...) |
            |                      +---------------+---------------+
            |                                      |
            |                                      | 1:N
            |                                      v
+-----------v-----------+         +-------------------------------+
|         Call          | <-------+         MinuteLedger          | (Append-Only)
|-----------------------|  (0..1) |-------------------------------|
| id                    |         | id                            |
| organization_id       |         | organization_id               |
| duration_sec          |         | call_id (nullable)            |
| status                |         | minute_grant_id (nullable)    |
| end_reason            |         | entry_type (PLAN/ADDON/...)   |
|   ("quota_exhausted") |         | seconds_delta (+/-)           |
+-----------------------+         | balance_after_seconds         |
                                  | created_at (IMMUTABLE)        |
                                  +-------------------------------+
```

---

## 2. Why Payment and Balance Are Separate Tables (5-Line Explanation)

1. A payment record is legal billing evidence (`MinutePackTransaction`) and must remain completely unchanged forever even if minutes expire, get refunded, or are disputed.
2. A single balance grant (`MinuteGrant`) can be created without any payment (such as courtesy customer support credits, promotional onboarding grants, or enterprise SLA adjustments).
3. A single payment creates a distinct entitlement with its own expiration window (`expires_at`), whereas an account balance is a dynamic pool consumed across hundreds of individual calls.
4. Keeping payment status (`CREATED` -> `PAID` -> `FAILED`) decoupled from active seconds prevents partial checkouts, webhooks delays, or network retries from prematurely inflating or locking live calling capacity.
5. In financial software engineering, separating the payment receipt from the entitlement balance and the ledger entry prevents destructive in-place updates, enabling 100% idempotent webhooks and zero double-credit bugs.

---

## 3. Component Roles in Live Calling & Metering

| Model | Ownership | Role in System |
|---|---|---|
| `Plan` | Platform | Defines monthly included quota (`max_minutes_per_month`), concurrency cap (`max_concurrent_calls`), and bounded call duration (`max_call_duration_sec`). |
| `MinutePack` | Platform | Super Admin-managed menu of extra minute packs available for organizations to buy. |
| `MinutePackTransaction` | Tenant | Auditable receipt for each Razorpay order, payment verification, and webhook callback with idempotency lock. |
| `MinuteGrant` | Tenant | Represents usable bucket of extra seconds with expiration lifecycle (`ACTIVE`, `EXHAUSTED`, `EXPIRED`, `REVOKED`). Consumed FIFO (soonest-expiring first). |
| `MinuteLedger` | Tenant | Immutable append-only transaction journal. Records every increment (grant, adjustment) and decrement (call usage, expiration) with running balance snapshots. |
| `Call` | Tenant | The voice interaction. Sets `end_reason = "quota_exhausted"` when gracefully terminated at zero available seconds. |
