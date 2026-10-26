# Architecture — Payment Orchestration Layer

This document explains how the system is put together and how a single payment
flows through it. It is written for a beginner audience: every term is
explained the first time it is used.

Throughout this document, text marked **[PDF]** is a direct requirement from
`493556A_Payment_Orchestration_Layer.pdf`. Text marked **[Recommendation]** is
a design decision we are proposing because the PDF leaves it open-ended.

## 1. What this system does, in one paragraph

A customer wants to pay for something. Instead of talking to one payment
gateway (like Razorpay) directly, the customer's payment goes through our
**orchestration layer** first. This layer picks the best of four gateways
(Razorpay, Stripe, PayU, UPI) based on which one is currently fast, cheap,
and reliable **[PDF]**. If that gateway fails, it automatically retries with
the next-best one, all within 2 seconds **[PDF]**. Every payment's history is
recorded permanently so nothing can be lost, forgotten, or silently
corrupted **[PDF]**.

## 2. High-level component diagram

```
                     ┌─────────────────────────┐
  Client / Test       │        FastAPI App       │
  Harness  ─────────▶ │                          │
                     │  ┌────────────────────┐  │
                     │  │   API Layer         │  │   (routes: /payments,
                     │  └─────────┬──────────┘  │    /webhooks, /gateways...)
                     │            │              │
                     │  ┌─────────▼──────────┐  │
                     │  │ Idempotency Service │  │   (blocks duplicate
                     │  └─────────┬──────────┘  │    requests)
                     │            │              │
                     │  ┌─────────▼──────────┐  │
                     │  │ Transaction State   │  │   (the single source of
                     │  │ Machine             │  │    truth for a payment's
                     │  └─────────┬──────────┘  │    lifecycle)
                     │            │              │
                     │  ┌─────────▼──────────┐  │
                     │  │ Gateway Router +    │  │   (picks the best
                     │  │ Circuit Breaker     │  │    gateway, skips broken
                     │  └─────────┬──────────┘  │    ones)
                     │            │              │
                     │  ┌─────────▼──────────┐  │
                     │  │ Gateway Adapters    │  │   (mock Razorpay/Stripe/
                     │  │ (mock)              │  │    PayU/UPI)
                     │  └─────────┬──────────┘  │
                     │            │              │
                     │  ┌─────────▼──────────┐  │
                     │  │ Webhook Pipeline    │◀─┼── gateway "calls back"
                     │  │ + Reconciliation    │  │    later with the result
                     │  └─────────┬──────────┘  │
                     └────────────┼──────────────┘
                                  │
                         ┌────────▼────────┐
                         │  PostgreSQL 15   │
                         └──────────────────┘
```

## 3. Components explained

- **API Layer** — the set of HTTP endpoints (`/api/v1/payments`, `/api/v1/webhooks/...`,
  etc.) a client calls. **[PDF — minimum 20 endpoints, Section A7.1]**
- **Idempotency Service** — before doing anything, checks "have I already
  seen this exact request?" using a client-supplied key, so a retried or
  double-clicked request never charges twice. **[PDF — Section A4]**
- **Transaction State Machine** — a strict rulebook of which "state" a
  payment can move to next (e.g. you can't go straight from `CREATED` to
  `REFUNDED`). Every transition is written to an audit log that can never be
  edited, only added to. **[PDF — Section A2]**
- **Gateway Router** — scores all four gateways using a weighted formula
  (success rate 35%, latency 20%, cost 20%, health 15%, payment-method fit
  10%) and picks the best one for each payment. **[PDF — Section A3]**
- **Circuit Breaker** — watches each gateway for repeated failures. If a
  gateway fails too many times in a row, it's temporarily taken out of
  rotation (like a fuse tripping) so we stop sending it traffic. **[PDF —
  Section A3.3]**
- **Gateway Adapters (mock)** — stand-ins for the real Razorpay/Stripe/PayU/UPI
  APIs. Since we can't call the real ones, these simulate realistic
  success/failure/timeout behaviour, controllable via special test headers.
  **[PDF — Section B4.3]**
- **Webhook Pipeline** — gateways tell us asynchronously what really
  happened to a payment (e.g. "it was captured"). This pipeline verifies the
  message is genuinely from the gateway, ignores duplicates, and only then
  updates the transaction state. **[PDF — Section A5]**
- **Reconciliation Engine** — a background job that periodically double-checks
  our records against what the gateway says happened, in case a webhook was
  lost. **[PDF — Section A5.5]**

## 4. How one payment flows through the system (step by step)

1. Client sends `POST /api/v1/payments` with an `Idempotency-Key` header.
2. **Idempotency Service** checks if this key was already processed. If yes,
   it returns the cached result instead of doing anything new.
3. A `transactions` row is created in state `CREATED`.
4. **Gateway Router** scores all healthy gateways and picks the best one →
   state moves to `ROUTE_SELECTED`.
5. The chosen **Gateway Adapter** is called to authorise the payment → state
   moves to `AUTH_INITIATED`, then to `AUTHORISED` or `AUTH_FAILED` based on
   the response.
6. If authorisation fails or times out, the **Circuit Breaker** records the
   failure and the **Router** picks the next-best gateway — this whole
   failover must complete in under 2 seconds. **[PDF — Section B3]**
7. The merchant later asks to capture the funds → state moves through
   `CAPTURE_INITIATED` to `CAPTURED` (or `PARTIALLY_CAPTURED`).
8. At some point, the gateway sends a **webhook** independently confirming
   (or correcting) the outcome. The **Webhook Pipeline** verifies its
   signature, checks it isn't a duplicate, and applies the state transition.
9. Every single state change from steps 3–8 is written to
   `transaction_state_log`, an append-only audit trail. **[PDF — Section A2.3]**
10. Every 15 minutes, the **Reconciliation Engine** checks any transaction
    that seems "stuck" against the gateway's own records and flags mismatches
    for review. **[PDF — Section A5.5]**

## 5. Technology choices

| Component | Choice | Why |
|---|---|---|
| Web framework | FastAPI | **[Recommendation]** Already installed in your `.venv`; matches "Option 1" in the PDF's approved stack list (Section E1); built-in Swagger docs satisfy the OpenAPI requirement for free. |
| ORM + migrations | SQLAlchemy + Alembic | **[Recommendation]** Also already installed; matches Option 1 in the PDF. |
| Database | PostgreSQL 15 | **[PDF]** — explicitly required (Section A6, B4.1). |
| Event/webhook queue | A Postgres table (no Redis yet) | **[Recommendation]** The PDF allows either Postgres `LISTEN/NOTIFY` or Redis Streams (Section A5.2) without mandating one. We're starting with Postgres-only to keep Day 1–2 simple; Redis can be added later if performance testing shows we need it. |
| Containerisation | Docker + docker-compose | **[PDF]** — required for grading (Section B4.1). Not set up yet — deferred to the Day 14 phase per the original project methodology. |

## 6. Security and data-integrity design decisions

These sections document decisions made during database schema review
(before any table was created), to guide whoever implements the
corresponding application code later.

### 6.1 Idempotency — implemented (Phase 3)

`app/services/idempotency.py`'s `IdempotencyService` is implemented and
tested (`tests/test_idempotency.py`, 9 tests). It uses exactly the atomic
`INSERT ... ON CONFLICT (merchant_id, key) DO NOTHING RETURNING ...`
pattern (not a race-prone "check then insert"), matching PDF Sections
A4.1/A8.2 and the Error #1 fix (merchant-scoped composite key).

**What's actually implemented and test-covered:**
- `begin(session, merchant_id, key, request_data)` — the entry point.
  Hashes `request_data` (SHA-256 of canonical JSON) and attempts the atomic
  insert. Returns an `IdempotencyResult` with `outcome="proceed"` for a new
  key, or `outcome="cached"` with the original `response_code`/
  `response_body` for an exact retry of an already-`COMPLETED` request.
- Commits internally immediately after winning the insert, **before**
  returning control to the caller — no database lock or open transaction
  is held while the caller does the actual (future: gateway) work.
- Raises `IdempotencyKeyConflictError` if the same key is reused with
  request data that hashes differently (detected via `request_hash`
  comparison) — never silently reprocesses, never returns the unrelated
  cached response.
- Raises `IdempotencyKeyInProgressError` if another request with the exact
  same key is still `PROCESSING`.
- `complete(session, merchant_id, key, response_code, response_body)` —
  call only on confirmed success.
- `fail(session, merchant_id, key, ...)` — call **only** on a *confirmed*
  failure (e.g. gateway returned a clean decline). Marks the row `FAILED`,
  which makes it eligible for `begin()` to atomically reclaim on a future
  retry with the same request data.
- **Deliberately does NOT treat an interrupted/unknown-outcome request as
  a failure.** If the caller's work raises an unexpected exception and
  never calls `complete()` or `fail()`, the row is left at `PROCESSING`.
  `begin()` never auto-reclaims a `PROCESSING` row, even past its
  `expires_at` — only a confirmed `FAILED` row is reclaimed. Rationale:
  blindly retrying an interrupted request risks double-charging if the
  underlying operation actually succeeded before whatever interrupted it;
  resolving a genuinely stuck `PROCESSING` row requires a human or a
  future reconciliation process (PDF Section A5.5), not an automatic
  retry. Tested directly in
  `test_interrupted_request_does_not_allow_blind_retry`.

**What is explicitly NOT yet done — integration is pending:**
- No payment-creation API endpoint exists yet to actually call
  `begin()`/`complete()`/`fail()` from a real request. This service is
  currently standalone and reusable, tested with fake request data, not
  wired into anything. Integration happens when
  `POST /api/v1/payments` (PDF Section A7.1) is eventually built.
- `request_data`'s contents are entirely up to the future caller to
  choose — this service does not know which fields belong to a payment
  request and does not strip volatile fields (e.g. timestamps) itself;
  the caller must pass only the fields that define the request's business
  identity.
- `response_body` is stored exactly as given — the caller is responsible
  for redacting anything sensitive before calling `complete()`/`fail()`,
  the same "redact before persistence" contract as
  `transaction_state_log.gateway_response` (Section 6.4 above).
- No automatic cleanup of expired `PROCESSING` rows past `expires_at` —
  this is a known, documented limitation, not an oversight.

### 6.2 Audit log protection — design and limitations

**[PDF]** Section A2.3 requires an immutable audit trail. Two complementary
protections are designed (migration `6b8f3a667d11`, not yet applied):

- **Trigger-based (database-wide):** a trigger on `transaction_state_log`
  and `processed_webhook_events` raises an exception on any `UPDATE` or
  `DELETE`, regardless of which role attempts it.
- **Role-based (deferred):** a restricted `payment_app` role (see
  `docs/database-permissions.md`) with no `UPDATE`/`DELETE` grant on these
  two tables — the application's everyday database connection simply
  wouldn't have the permission to attempt it.

**Limitations — read before relying on this:**
- A **superuser** (or the table owner) can disable or drop the trigger
  entirely (`ALTER TABLE ... DISABLE TRIGGER`), or re-grant permissions to
  any role. Neither protection defends against a deliberate, privileged
  actor — they defend against **application bugs** and a **restricted,
  everyday app connection**, which is the realistic threat for this project.
- The role-based protection only works if the application *always* connects
  using the restricted role, never a superuser account, for normal
  operation. Migrations themselves will still need a more privileged
  account to run `CREATE TABLE`/`CREATE TRIGGER` etc.
- Neither protection prevents row insertion with incorrect *content* (e.g. a
  bug that logs the wrong `to_state`) — they only prevent modifying or
  deleting a row *after* it's written. Correctness of what gets written is
  the `TransactionStateMachine`'s responsibility (Section 5 of
  `docs/state-machine.md`).

### 6.3 Currency validation — two layers, not one

**Database layer (migration `729c4f4a4d44`):** a `CHECK` constraint restricts
`transactions.currency` to a short, explicit allow-list: `INR`, `USD`,
`EUR`, `GBP`. **[Recommendation]** `INR` covers the three INR-only gateways
(Razorpay, PayU, UPI per PDF Section A1.3); the other three cover Stripe's
multi-currency support without opening the column to arbitrary 3-letter
strings. This constraint **accepts**: any transaction tagged with one of
these 4 codes. It **rejects**: anything else (e.g. `'XYZ'`, `'JPY'`,
lowercase `'inr'`, empty string) — the insert simply fails.

**What this constraint deliberately does NOT do:** check that the chosen
*gateway* actually supports the given currency (e.g. nothing in the database
stops `currency='USD'` being combined with `gateway='razorpay'`, which is
INR-only in real life). A `CHECK` constraint cannot reference another table
in Postgres, so this is structurally an **application-level** check: the
future `GatewayRouter` must cross-reference `gateway_config` before
confirming a route. This is documented here as a requirement for that
future code, not implemented yet.

### 6.4 PII and secret redaction — specification (not yet implemented)

**[PDF]** Section A2.3 requires `gateway_response` to be stored with "PII
redacted." This specifies exactly what that means and where it must happen;
the redaction function itself will be built and unit-tested in the Day 3-4
phase, per your request to defer implementation.

**Must be redacted or excluded entirely, wherever gateway data is persisted
to `transaction_state_log.gateway_response` *or* written to any application
log/exception message:**
- Passwords (defensive — should never appear, but strip if present)
- API secrets and webhook signing secrets
- Access tokens / bearer tokens / session tokens
- Card security code (CVV/CVC) — must **never** be stored or logged at all,
  not even redacted-in-place; it must be dropped before the payload is
  touched by any storage or logging code
- Full card number (PAN) — keep at most the last 4 digits
- Full UPI VPA — mask the local part (e.g. `jo••••@okaxis`)
- Customer personal information not required for the record (full name,
  email, phone) — redact or hash if not essential to the transaction record
- **Sensitive values appearing inside exception messages or log lines** —
  this is a distinct injection point from DB storage: a stack trace or log
  statement that accidentally `str()`s a raw request/response object can
  leak all of the above just as easily as a database column can. (This
  project's own conversation history has one real example of exactly this
  kind of leak — see the database-setup phase — which is why this is called
  out explicitly rather than assumed to be obvious.)

**Where it must run:** inside each gateway adapter / webhook handler,
**immediately after receiving a gateway response and before it is used
anywhere else** — before it's inserted into `transaction_state_log`, and
before it's passed to any logger or exception handler. It must never be
"store/log first, redact later" — redaction has to happen at the single
point where the raw response first enters application code, so every
downstream consumer (DB insert, logs, error messages) only ever sees the
already-redacted version.

**How it will be tested later:** unit tests will feed the function payloads
containing known fake secrets/PII and assert the raw values never appear in
the output — including nested inside JSON structures, not just top-level
fields.

## 6.5 Gateway-name consistency — VARCHAR vs. foreign key (explained, not changed)

**Current design:** `gateway` columns across several tables
(`transactions`, `gateway_routes`, `gateway_health_metrics`, `webhook_queue`,
`processed_webhook_events`) are plain `VARCHAR(50)` values matched by
convention against `gateway_config.gateway` (the PK) — there is **no**
database-level foreign key enforcing this.

**Risks of the current approach:**
- A typo or inconsistent casing (`'Razorpay'` vs `'razorpay'`) would be
  silently accepted and could fragment health/routing data for what should
  be treated as one gateway.
- Nothing stops a value that doesn't correspond to any real configured
  gateway from being inserted anywhere.

**Why it's not simply "wrong":**
- `gateway_config` is currently table #11 in the migration (created late),
  while tables that would need to reference it (`transactions` is #2,
  `gateway_routes` is #4) are created earlier. Adding true FKs requires
  reordering table creation so `gateway_config` exists first — a real
  restructuring of the migration, not a one-line addition, which is why
  it hasn't been done without your explicit go-ahead.
- The target table only needs to *exist* at FK-creation time (not be
  populated) — so the reordering concern is about table creation order
  within the migration, not about needing seed data in this same migration.

**Advantages of adding a real FK (future option):** true referential
integrity; the exact fragmentation risk above becomes structurally
impossible; matches the PDF's own framing of `gateway_config` as the
reference table for gateway identity (Section A6.1).

**Disadvantages:** migration restructuring now; slightly less flexibility
for early mock/test gateway values that aren't yet registered.

**[Recommendation] Simplest reliable design for now, consistent with the
PDF:** keep the current `VARCHAR` columns, but add an **application-level**
constant/enum (e.g. `RAZORPAY`, `STRIPE`, `PAYU`, `UPI`) that all gateway
adapters and routing code use instead of raw strings — this removes the
typo risk without any migration changes. Revisit adding real FKs as a
**separate, later migration** once `gateway_config` is seeded (Day 7-8 per
the PDF's schedule) and the table set has stabilised.

## 7. Open design questions (flagged, not yet decided)

These are genuine ambiguities in the PDF that we should decide deliberately,
not by accident, before they affect the schema:

- **Multi-tenancy:** FS-13 (p.28) requires idempotency keys to be scoped by
  `merchant_id`, implying a multi-merchant concept, but the rest of the PDF
  mostly describes a single-merchant system (PayFlow Commerce). We should
  decide: build genuine multi-tenancy, or just add the `merchant_id` column
  for schema-correctness without full multi-tenant features? **[Recommendation
  — pending your decision]**
- **Circuit breaker concurrency in HALF-OPEN:** the PDF says "a single test
  request" is allowed through during HALF-OPEN (Section A3.3) but doesn't
  specify what happens if multiple requests arrive simultaneously during
  that state. We'll need an atomic flag/lock to guarantee only one gets
  through. **[Recommendation]**
- **Mock settlement data:** reconciliation (FS-11) assumes a "gateway
  settlement report" exists. Since gateways are mocked, our mock adapters
  will need to expose a settlement-status endpoint ourselves. **[Recommendation]**

## 8. Proposed folder structure

```
payment_orchestration_layer/
├── app/
│   ├── api/            # route handlers
│   ├── core/            # config, logging, security helpers
│   ├── models/           # SQLAlchemy ORM models
│   ├── schemas/          # Pydantic request/response schemas
│   ├── services/          # state machine, router, circuit breaker, idempotency, webhooks, reconciliation
│   ├── gateways/          # mock gateway adapters
│   └── db/               # session management
├── migrations/            # Alembic migration scripts
├── docs/                  # this file, state-machine.md, errors-found.md,
│                          # database-schema.md, database-permissions.md
├── tests/
├── alembic.ini
├── .env.example
└── .gitignore
```

So far: `app/main.py` and `app/__init__.py` (the health-check app), the
`docs/` folder, and two Alembic migration files (schema + audit trigger) —
written but **not applied** to the database. No models, routes, gateway
adapters, state machine, or idempotency/webhook/redaction logic have been
implemented yet — intentionally, per the current project phase.
