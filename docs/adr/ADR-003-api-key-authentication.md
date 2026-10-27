# ADR-003: API-Key Authentication and Merchant Authorization

- **Status:** Accepted
- **Date:** Phase 11 (gap-remediation pass)
- **PDF reference:** Section A7.1, Day 11-12 ("Implement authentication
  middleware (API key based)")

## Context

Every API endpoint was previously unauthenticated, and `merchant_id` was a
client-supplied field in the request body — meaning any caller could create,
read, or mutate transactions as *any* merchant simply by naming a different
UUID. This was flagged as the single most severe gap in a prior audit of
this project against the PDF spec.

## Decision

1. **Identity comes only from `Authorization: Bearer <raw_api_key>`**,
   verified against `merchants.api_key_hash` (SHA-256 of the raw key —
   [`app/core/auth.py`](../../app/core/auth.py)). `merchant_id` was removed
   from `PaymentCreateRequest` entirely; every endpoint that previously read
   `body.merchant_id` now uses the authenticated `current_merchant.id`.
2. **Cross-tenant authorization** is enforced per call site by comparing
   `transaction.merchant_id == current_merchant.id`
   ([`app/api/payment_operations.py`](../../app/api/payment_operations.py)'s
   `_load_owned_transaction`). A transaction owned by a different merchant
   returns the exact same `404 TRANSACTION_NOT_FOUND` as a genuinely
   nonexistent one — **not** `403` — so this API can never be used to
   enumerate which transaction IDs exist under another merchant's account.
3. **Webhook receivers are intentionally NOT covered by this
   authentication** — they authenticate via each gateway's own signature
   scheme (HMAC or PayU's salted SHA-512, see ADR-002), which is the
   correct trust boundary for a request that originates from the gateway,
   not from a merchant holding an API key.
4. **Gateway/routing/analytics/reconciliation endpoints require a valid
   API key but perform no merchant-level scoping** — these are
   platform-wide operational endpoints, not merchant-owned resources (see
   Section 6 "Known limitations" below).

## Rationale

- SHA-256 (unsalted) matches how high-entropy, machine-held API tokens are
  conventionally hashed (the same approach GitHub/Stripe use for their own
  API tokens) — salting is a mitigation against *low-entropy, human-chosen*
  secrets (passwords), which an API key is not; salting would also require
  storing/looking-up by salt, defeating the point of a direct equality
  lookup during authentication.
- Returning `404` (not `403`) for cross-tenant access is a deliberate
  information-disclosure choice: confirming a transaction ID *exists*
  under another merchant, even without exposing its contents, is itself a
  minor leak in a multi-tenant payment system.

## Alternatives considered

- **JWT-based auth:** rejected as unnecessary complexity for this
  project's scope — no session/expiry semantics are needed (an API key is
  a long-lived machine credential, not a user session), and JWTs would add
  a signing-key management concern this project doesn't otherwise have.
- **A separate "admin" role/credential** for the gateway-config,
  routing-config, and reconciliation-trigger endpoints: considered, but
  this project has no role system at all, and inventing one just for these
  four endpoints would have been scope beyond what the audited requirement
  ("API-key based auth middleware") actually asked for. Flagged explicitly
  as a known limitation instead of silently assumed away.

## Consequences

- **Known limitation:** any valid merchant API key can read gateway
  health/metrics, change gateway/routing configuration
  (`PUT /gateways/{name}/config`, `PUT /routing/config`), and trigger
  reconciliation for the ENTIRE platform, not just their own data. A real
  production deployment would need a distinct admin credential/role for
  these endpoints before going live.
- **Known limitation:** there is no merchant self-service "create
  account / rotate API key" endpoint. Merchants and their `api_key_hash`
  are provisioned directly in the database (e.g. the `merchant` test
  fixture, or a manual `INSERT`). Building merchant onboarding was out of
  scope for "verify a presented key," which is what the audited
  requirement asked for.
- Every existing test that calls the API had to authenticate as *some*
  merchant. `tests/conftest.py`'s `client` fixture now depends on the
  `merchant` fixture and sets a default `Authorization` header at
  TestClient construction — since httpx merges a client's default headers
  with any per-call `headers=` override, every existing test that only
  overrode `Idempotency-Key`/`X-Mock-*` kept authenticating correctly
  with zero changes. Only tests that needed to act as a *second*, distinct
  merchant (FS-13's idempotency-key-collision scenario) needed an explicit
  `Authorization` override.
