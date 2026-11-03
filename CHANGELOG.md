# Changelog

Payment Orchestration Layer with Multi-Gateway Failover (PDF 493556A, ZeTheta
internship project). PDF Day 15 deliverable: "Write a CHANGELOG.md
summarising what was built." Entries below are grouped by project phase, not
strictly one-per-commit, and summarize what each phase actually added.

## Baseline (schema, state machine, idempotency, mock adapters)

- Initial PostgreSQL schema via Alembic (10+ tables, PDF A6.1): `merchants`,
  `transactions`, `transaction_state_log`, `idempotency_keys`,
  `processed_webhook_events`, `gateway_health_metrics`, `reconciliation_log`,
  `refunds`, `gateway_config`, `routing_config`, `gateway_routes`. All
  financial amounts stored as `BigInteger` paise (PDF A6.2 — never `FLOAT`).
- `TransactionStateMachine`: 21 documented states (PDF minimum 12),
  pessimistic locking (`SELECT ... FOR UPDATE`), and an immutable audit
  trail (`transaction_state_log`) protected by a Postgres trigger that
  rejects `UPDATE`/`DELETE` outright (PDF A2.3's "regulatory requirement").
- `IdempotencyService`: atomic `INSERT ... ON CONFLICT DO NOTHING`,
  merchant-scoped composite key (`merchant_id`, `key`) — resolves PDF
  FS-13's multi-tenant requirement, which the PDF's own A4.2 schema (a
  single-column key) would not have supported.
- Four mock gateway adapters (Razorpay, Stripe, PayU, UPI) behind one
  `PaymentGatewayAdapter` protocol, with five-category outcome
  classification (`CONFIRMED_SUCCESS`/`CONFIRMED_FAILURE`/
  `PENDING_OR_PROCESSING`/`AMBIGUOUS_OR_UNKNOWN`/
  `UNRECOGNIZED_PROVIDER_RESPONSE`) — see ADR-002.

## Payment creation (`POST /api/v1/payments`)

- Durable-before-gateway-call sequencing: `CREATED -> ROUTE_SELECTED ->
  AUTH_INITIATED` all commit BEFORE the mock adapter is ever called, so a
  crash mid-request can never produce "a gateway call with zero record of
  trying."
- Outcome-to-idempotency mapping: only `CONFIRMED_SUCCESS`/
  `CONFIRMED_FAILURE` ever resolve the idempotency key; everything else
  leaves it `PROCESSING` (safe-to-retry only once the ambiguity is
  resolved, never blindly).

## Audit coverage, routing engine, circuit breaker (PDF Section A3)

- `log_non_transition_event()` — records non-transitioning gateway outcomes
  (timeouts, ambiguous responses) to the audit trail without corrupting the
  state machine's transition semantics.
- `GatewayRouter`: the exact PDF A3.2 weighted scoring formula, weights
  configurable in the database (not hardcoded, per A3.1).
- `CircuitBreakerService`: CLOSED/OPEN/HALF_OPEN, thresholds configurable
  per gateway.

## Capture / void / refund / read-only payment endpoints

- `GET/POST /payments/{id}` family: capture (full and partial), void,
  refund, timeline, refund listing — same idempotency-before-validation
  ordering and outcome-category safety rules as payment creation.

## Webhook ingestion pipeline (PDF Section A5)

- Signature verification for all four gateways (HMAC-SHA256 for
  Razorpay/Stripe/UPI against the RAW request body; PayU's actual
  salted-SHA-512 scheme, not HMAC — see
  `app/webhooks/signatures.py`'s docstring for the distinction).
- Atomic deduplication via `processed_webhook_events`, amount/currency
  cross-check (the direct fix for this project's own C4 "Webhook Replay
  Fraud" case study), graceful no-op on an already-resolved/out-of-order
  transaction (FS-02, FS-06).

## Reconciliation engine (PDF Section A5.5, FS-11)

- `SELECT ... FOR UPDATE SKIP LOCKED` work-queue pattern (one row locked,
  processed, and committed at a time — never a batch, so no single commit
  releases locks on rows still waiting to be processed).
- Stale-pending resolution vs. settlement-mismatch anomaly detection
  (flagged for human review, never auto-refunded — FS-11's explicit
  requirement).

## FS-01..FS-15 scenario tests (PDF Section B2)

- One explicit, named test per PDF failure scenario. Honesty notes
  embedded directly in the docstrings of FS-01, FS-04, FS-07, and FS-14
  state exactly which part of the PDF's literal expected behavior
  (automatic cross-gateway failover, in-request exponential-backoff retry,
  DB-connection-pool infrastructure) is deliberately not implemented, and
  why — see `README.md`'s "Known limitations."

## Docker Compose, README

- `Dockerfile` (Python 3.12-slim), `docker-compose.yml` (Postgres
  healthcheck + `depends_on: condition: service_healthy`, migrations run
  at container start, not build time), comprehensive `README.md`.

## Gap-remediation pass: missing endpoints, auth, PII redaction, routing/CB completeness

Closes the mandatory gaps found in a follow-up audit against the PDF spec:

- **Authentication & authorization** (`app/core/auth.py`, ADR-003):
  `Authorization: Bearer <api_key>` on every merchant-facing endpoint;
  `merchant_id` is no longer a client-supplied field. Cross-tenant access
  to another merchant's transaction returns `404`, not `403`, so this API
  can't be used to enumerate another merchant's transaction IDs.
- **PII/secret redaction** (`app/core/redaction.py`): wired into every
  call site that persists a `gateway_response`, per PDF A2.3 — closes a
  gap that had been explicitly specified in `docs/architecture.md` early
  in the project but deferred and never built.
- **9 previously-missing PDF A7.1 endpoints:**
  `GET /payments?merchant_order_id=`, `GET /gateways`,
  `GET/PUT /gateways/{name}/config`, `GET /gateways/{name}/health`,
  `GET /gateways/{name}/metrics`, `GET/PUT /routing/config`,
  `GET /analytics/success-rate`, `GET /analytics/volume`,
  `GET /api/v1/health`.
- **Circuit breaker per-payment-method granularity** (PDF A3.3): a
  fallback-to-aggregate read model so a payment method with no history of
  its own is judged by the gateway's overall health, not treated as having
  "zero evidence."
- **Router's HALF_OPEN tie-break rule** (PDF A3.2, literal text): prefer
  the runner-up candidate over a HALF_OPEN winner unless the score gap
  exceeds 20%.
- **Documentation:** `docs/routing-algorithm.md`,
  `docs/api-specification.yaml` (OpenAPI 3.1, generated live from the
  FastAPI app — not hand-maintained, so it can never drift out of sync),
  `docs/adr/ADR-001` through `ADR-003`, `docs/test-coverage-report.md`,
  this file.

300+ tests passing throughout; see `docs/test-coverage-report.md` for the
current coverage breakdown and `README.md` for the full, current list of
known limitations.

## Performance pass: connection-pool exhaustion, then p95 latency (real Docker + k6)

Two follow-up performance investigations, both against the REAL Docker
Compose + k6 stack (not estimates):

- **Connection-pool exhaustion** (`docs/performance-diagnosis.md`): a
  100-VU k6 run showed a 75.93% failure rate from
  `sqlalchemy.exc.TimeoutError: QueuePool ... timeout`. Root cause:
  SQLAlchemy's engine was left at library defaults (15 connections per
  process) while every request holds one connection for its entire
  lifetime. Fixed via explicit `pool_size=20, max_overflow=20`
  (`app/db/session.py`) and 4 uvicorn worker processes
  (`docker-compose.yml`), each reasoned against PostgreSQL's actual
  connection limit and the worker count, not blindly increased.
- **p95 latency** (`docs/performance-diagnosis-p95.md`): with the pool
  bug fixed, p95 was still 1.7s against a <1000ms target. Four further,
  evidence-based fixes: (1) batched 6 separate per-request commits down
  to 3 in `POST /api/v1/payments` (safe — see that doc for the full
  crash-safety reasoning, re-verified by 310 passing tests including 3
  new commit-count regression tests), (2) eliminated a duplicate
  `model_dump(mode="json")` call found in every payment/capture/void/
  refund response path, (3) reduced uvicorn's per-request access-log
  overhead under Docker's logging driver, (4) raised Postgres's
  `max_connections` (100 → 200) and `shared_buffers` (128MB → 256MB) to
  match the already-reasoned 4-workers × 40-connections-each worst case.
  Result: p95 1.70s → 1.14s (33% better), throughput 81 → 212 req/sec
  (160% better), failure rate 0.19% → 0.00%. **The <1000ms p95 target is
  still not met** — reported honestly; the remaining bottleneck is
  confirmed CPU-bound in the application process (via `docker stats`),
  not the database, and closing it further would need CPU profiling
  (attempted, blocked by this container's own non-root security
  hardening) or a larger ORM-to-raw-SQL rewrite judged too risky to
  attempt without that evidence.

## Final verification and webhook queue implementation (October 2026)

### Asynchronous webhook processing

* Replaced synchronous webhook processing with a persistent PostgreSQL-backed `webhook_queue`.
* Webhook endpoints verify signatures, validate incoming payloads, store events in the queue, and return an HTTP 200 queued response.
* Implemented a background worker that claims queued events using PostgreSQL `FOR UPDATE SKIP LOCKED`.
* Added transaction and payment-detail validation before applying state transitions.
* Implemented duplicate-event protection using processed webhook event records.
* Added retry handling with exponential backoff and a maximum retry limit.
* Events that exhaust their retries or fail validation are moved to the dead-letter queue (DLQ).
* Updated webhook API and failure-scenario tests to cover the asynchronous workflow.

### Final verification results

* **Test suite:** 311 passed, 1 skipped, 0 failed.
* **Code coverage:** 91%, exceeding the required 80%.
* **API endpoints:** 23 registered endpoints.
* **Docker startup:** 26.82 seconds, meeting the 60-second target.
* **Database:** PostgreSQL container reached healthy status.
* **Health check:** API health endpoint returned HTTP 200.

### Final performance benchmark

Final real Docker Compose + k6 benchmark results:

* **Throughput:** 211.8 requests/second (target: 100 requests/second).
* **Failure rate:** 0.00% when rounded to two decimal places.
* **p95 latency:** 1.14 seconds (target: below 1 second).

The throughput and failure-rate targets were met. The p95 latency target remains unmet by approximately 140 milliseconds. This limitation is documented in `docs/performance-diagnosis-p95.md`; no claim is made that all performance targets were achieved.

## Durable webhook queue processing (PDF A8.3 Dead Letter Queue pattern)

`app/api/webhooks.py` was rewired to durably enqueue verified webhook
events (`webhook_queue` — part of the original baseline migration,
previously unused) rather than processing them inline during the
request. `app/services/webhook_queue.py` implements claiming
(`SELECT ... FOR UPDATE SKIP LOCKED`), deduplication, the amount/currency
cross-check, state transitions, exponential-backoff retries, and DLQ for
exhausted/permanently-invalid events. `app/worker.py` is the standalone
process that drives it, run as its own `docker-compose.yml` service —
**not** code started from inside the FastAPI app, specifically because
the web tier runs 4 `uvicorn` worker processes and an in-process worker
would start 4 uncoordinated copies of itself.

**A regression found and fixed in this pass:** that exact duplication
problem had already occurred once — a worker loop previously WAS started
from a FastAPI `lifespan` hook (with a literal duplicated/buggy
double-`yield` in the cleanup code), and the apparent "fix" for its
4-copies problem was silently dropping `docker-compose.yml`'s `app`
service to a single `uvicorn` worker, undoing the separately-verified
pool/throughput fix from the p95 investigation above without any
record of why. Restored `--workers 4` (and `--log-level warning`, also
reverted) on `app`, removed the in-process worker entirely, and added
`worker` as its own service with a health-check-gated startup sequence
(`worker` waits for `app` to be healthy — i.e. already migrated — before
starting, so only one service ever runs `alembic upgrade head`).

Verified end-to-end against the real Docker stack (not just unit tests):
a real signed webhook POSTed to the running `app`, claimed and processed
by the running `worker`, confirmed via the transaction's state actually
changing; and a real `docker compose stop worker` confirmed graceful
SIGTERM handling. 23 new tests (`tests/test_webhook_queue.py`,
`tests/test_worker.py`) cover retry backoff math, DLQ-after-exhaustion,
transient-failure-then-successful-retry, concurrent workers never
double-claiming the same event (6 threads, 6 real DB connections), and
the worker's shutdown-signal handling. Full architecture, retry/DLQ
design, and known limitations: `docs/webhook-queue.md`.

## Bounded automatic cross-gateway failover (PDF Section B3)

`POST /api/v1/payments` now permits at most ONE automatic retry against
a different gateway after a `CONFIRMED_FAILURE` — two total
authorization attempts per request, never more — gated on all three
conditions from `docs/payment-outcome-design-proposal.md` Section 2.0:
confirmed non-success, `RetrySafety.SAFE_TO_RETRY` (opted into
per-decline-reason by the adapter, not assumed), and an independently
verified, provider-specific retry policy
(`app.gateways.base.FAILOVER_RETRY_POLICY_VERIFIED_GATEWAYS` — PayU
excluded by name, pending its unresolved txnid-reuse-semantics gap).
Reuses the existing `AUTH_FAILED -> ROUTE_SELECTED -> AUTH_INITIATED`
transitions (present in the state machine before this feature, simply
unused by this endpoint) and the same idempotency key/lifecycle as the
original attempt — never a new one. `GatewayRouter.select()`
(`app/services/router.py`) gained an `exclude` parameter so a failover
attempt can never re-select an already-tried gateway, and a
`persist_as_selected` parameter to accommodate a real, pre-existing
schema constraint found while building this (see below).

**No real gateway's decline is retry-safe.** No adapter's ordinary
decline path was changed. The only way to exercise automatic failover
at all is a new, explicitly named, MOCK-ONLY test scenario
(`X-Mock-Response: decline_retryable_mock_only`, implemented in the
shared `BaseMockGatewayAdapter._simulate()`), built solely to drive the
orchestration mechanism in tests — it is not evidence about any real
Razorpay/Stripe/PayU/UPI decline's actual retry safety. Ambiguous/
pending/unrecognized outcomes (timeout, 5xx, rate-limit, gateway-down)
remain, and must remain, never failover candidates.

**A real schema constraint found during implementation, not altered:**
`gateway_routes` has a pre-existing partial unique index allowing at
most one `selected=True` row EVER per transaction
(`ix_gateway_routes_one_selected_per_transaction`), which does not fit a
second successful routing event for the same transaction. Per this
feature's no-schema-changes constraint, the index was left untouched —
a failover's routing call still records every candidate it scored
(`persist_as_selected=False`), and the authoritative record of which
gateway a failover attempt actually used is `transaction_state_log`'s
second `ROUTE_SELECTED` entry, not a second `gateway_routes` "selected"
flag.

12 new tests (`tests/test_payment_failover.py`), plus 4 new router-level
`exclude` tests (`tests/test_router.py`) and 2 new mock-scenario tests
(`tests/test_gateway_adapters.py`), cover: a safe decline failing over
to a second gateway and succeeding; two safe declines terminating at
`AUTH_FAILED` (the attempt bound); an ordinary unsafe decline and every
ambiguous/pending outcome never triggering failover (regression guards);
no eligible second gateway handled cleanly; PayU excluded even given the
safe mock scenario; two distinct routing events with correct state
history; idempotency preserved (including a replay) across the full
chain; circuit-breaker attribution to the correct gateway per attempt;
and the chain completing well under 2 seconds **locally, against mocks
only** in the unit test. Separately, ONE real Docker end-to-end run
(the running `app`/`worker`/`postgres` stack, a real HTTP request via
`curl`, no artificial delay) measured a razorpay retry-safe mock
decline followed by a UPI success, two authorization attempts, final
state `AUTHORISED`, HTTP 201, in **0.5588 seconds total request time**
(`curl -w "%{time_total}"`). This is ONE measured run under that
specific local condition — it demonstrates the 2-second target was met
under that condition, NOT a statistical guarantee, NOT a claim about
production latency or real-provider network calls, and NOT a claim about
any real gateway's retry safety (the decline was the named, mock-only
test scenario). Repeated runs and/or a k6-style benchmark would be
needed for a stronger claim.
Full suite: 358 passed, 1 skipped, 1 deselected (the pre-existing
real-connection concurrency test), 0 failed; 94% overall coverage,
`app/api/payments.py` itself at 100%.

