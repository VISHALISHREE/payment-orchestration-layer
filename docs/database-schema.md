# Database Schema (Proposed — not yet created)

This document reflects the final schema design after your review. Tables are
designed here but **not yet created in the database** — that step waits for
your explicit go-ahead.

Per Section A6.1 of the PDF, 10 tables are the required minimum. Two more
(`merchants`, `webhook_queue`) are added here, justified below, as the PDF
explicitly allows ("You may add additional tables as needed").

## Decisions made

- **Money:** all amounts stored as `BIGINT` representing paise (₹100.50 →
  `10050`), per your choice — matches the PDF's stated preference for
  performance-critical systems (Section A6.2).
- **State:** stored as `VARCHAR(30)` with a `CHECK` constraint listing the
  allowed values, per your choice — easy to extend, still DB-enforced.

## Entity relationship overview

```mermaid
erDiagram
    MERCHANTS ||--o{ TRANSACTIONS : owns
    MERCHANTS ||--o{ IDEMPOTENCY_KEYS : scopes
    TRANSACTIONS ||--o{ TRANSACTION_STATE_LOG : logs
    TRANSACTIONS ||--o{ GATEWAY_ROUTES : routed_via
    TRANSACTIONS ||--o{ REFUNDS : refunded_by
    TRANSACTIONS ||--o{ RECONCILIATION_LOG : reconciled_in
    TRANSACTIONS ||--o{ PROCESSED_WEBHOOK_EVENTS : confirmed_by
```

`gateway_config`, `routing_config`, `gateway_health_metrics`, and
`webhook_queue` are configuration/operational tables not directly tied to a
single transaction by foreign key.

## 1. `merchants` *(added)*

**Why added:** FS-13 (p.28) requires idempotency keys to be scoped by
`merchant_id`, implying a multi-merchant concept that isn't otherwise
modeled in the PDF's 10-table list.

| Column | Type | Notes |
|---|---|---|
| id | UUID | PK |
| name | VARCHAR(255) | NOT NULL |
| api_key_hash | VARCHAR(255) | NOT NULL — for API key auth (Section A7) |
| created_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |

## 2. `transactions`

| Column | Type | Notes |
|---|---|---|
| id | UUID | PK |
| merchant_id | UUID | NOT NULL, FK → merchants(id) |
| merchant_order_id | VARCHAR(255) | NOT NULL |
| amount_paise | BIGINT | NOT NULL |
| captured_amount_paise | BIGINT | tracks partial captures |
| currency | VARCHAR(3) | NOT NULL DEFAULT 'INR', CHECK IN ('INR','USD','EUR','GBP') |
| state | VARCHAR(30) | NOT NULL, CHECK IN (12 states, see state-machine.md) |
| gateway | VARCHAR(50) | nullable until routed |
| gateway_reference | VARCHAR(255) | gateway's own transaction id |
| payment_method | VARCHAR(50) | card / upi / netbanking / wallet |
| version | INTEGER | NOT NULL DEFAULT 1 — optimistic locking (Section A8.1) |
| created_at, updated_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |

Indexes: **unique** on `(merchant_id, merchant_order_id)` — confirmed
business rule: one order id maps to at most one transaction per merchant; a
retried/declined payment must use a new order id, not reuse the same one —
plus `gateway_reference`, `state`, `created_at`.

## 3. `transaction_state_log` (immutable)

| Column | Type | Notes |
|---|---|---|
| id | UUID | PK |
| transaction_id | UUID | NOT NULL, FK → transactions(id) |
| from_state | VARCHAR(30) | nullable (first transition has no "from") |
| to_state | VARCHAR(30) | NOT NULL |
| event | VARCHAR(100) | NOT NULL |
| gateway_reference | VARCHAR(255) | |
| gateway_response | JSONB | PII redacted before storing |
| metadata | JSONB | e.g. IP, user agent |
| created_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |
| created_by | VARCHAR(100) | system/service name |

Indexes: `transaction_id`, `created_at`, `(from_state, to_state)`.
**Application rule:** insert-only — rows are never updated or deleted.

## 4. `gateway_routes`

| Column | Type | Notes |
|---|---|---|
| id | UUID | PK |
| transaction_id | UUID | NOT NULL, FK → transactions(id) |
| gateway | VARCHAR(50) | NOT NULL |
| score | NUMERIC(5,4) | 0.0000–1.0000 |
| success_rate_component | NUMERIC(5,4) | |
| latency_component | NUMERIC(5,4) | |
| cost_component | NUMERIC(5,4) | |
| health_component | NUMERIC(5,4) | |
| fit_component | NUMERIC(5,4) | |
| selected | BOOLEAN | NOT NULL DEFAULT false |
| created_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |

Indexes: `transaction_id`, `gateway`, `score`; a **partial unique index** on
`transaction_id` WHERE `selected` — guarantees at most one row per
transaction can be marked as the selected gateway (zero is allowed — e.g.
before routing happens, or if routing failed entirely).

## 5. `idempotency_keys` (fixed per Error #1)

| Column | Type | Notes |
|---|---|---|
| merchant_id | UUID | NOT NULL |
| key | VARCHAR(255) | NOT NULL |
| request_hash | VARCHAR(64) | NOT NULL — SHA-256 of request body |
| status | VARCHAR(20) | NOT NULL DEFAULT 'PROCESSING', CHECK IN ('PROCESSING','COMPLETED','FAILED') |
| response_code | INTEGER | |
| response_body | JSONB | |
| created_at, updated_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |
| expires_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() + INTERVAL '24 hours' |

**Primary key:** `(merchant_id, key)` — composite, correcting Error #1.
Index: `expires_at` WHERE `status != 'COMPLETED'`.

## 6. `processed_webhook_events`

| Column | Type | Notes |
|---|---|---|
| event_id | VARCHAR(255) | NOT NULL |
| gateway | VARCHAR(50) | NOT NULL |
| event_type | VARCHAR(100) | NOT NULL |
| payload_hash | VARCHAR(64) | NOT NULL |
| transaction_id | UUID | FK → transactions(id), nullable |
| processed_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |

**Primary key:** `(gateway, event_id)` — composite, per PDF Section A5.4
(different gateways may reuse event IDs).

## 7. `webhook_queue` *(added)*

**Why added:** implements the Dead Letter Queue pattern from Section A8.3,
which the PDF describes in detail (including a full `CREATE TABLE`) but
doesn't list by name in the A6.1 minimum-tables table. Needed so a failed
webhook is never silently lost.

| Column | Type | Notes |
|---|---|---|
| id | BIGSERIAL | PK |
| gateway | VARCHAR(50) | NOT NULL |
| event_id | VARCHAR(255) | NOT NULL |
| payload | JSONB | NOT NULL |
| signature | TEXT | NOT NULL |
| status | VARCHAR(20) | DEFAULT 'PENDING', CHECK IN ('PENDING','PROCESSING','COMPLETED','FAILED','DLQ') |
| retry_count | INTEGER | NOT NULL DEFAULT 0 |
| max_retries | INTEGER | NOT NULL DEFAULT 3 |
| next_retry_at | TIMESTAMPTZ | |
| error_message | TEXT | |
| created_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |
| processed_at | TIMESTAMPTZ | |
| transaction_id | UUID | nullable, FK → transactions(id) — set once the webhook is matched to a transaction; NULL until then |

Indexes: `next_retry_at` WHERE `status IN ('PENDING','FAILED')`; `transaction_id`.

## 8. `gateway_health_metrics`

| Column | Type | Notes |
|---|---|---|
| id | BIGSERIAL | PK |
| gateway | VARCHAR(50) | NOT NULL |
| payment_method | VARCHAR(50) | circuit breaker is per-gateway AND per-payment-method (Section A3.3) |
| window_start | TIMESTAMPTZ | NOT NULL |
| success_count | INTEGER | NOT NULL DEFAULT 0 |
| failure_count | INTEGER | NOT NULL DEFAULT 0 |
| p95_latency_ms | INTEGER | |
| circuit_state | VARCHAR(20) | DEFAULT 'CLOSED', CHECK IN ('CLOSED','OPEN','HALF_OPEN') |
| recorded_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |

Indexes: `gateway`, `recorded_at`.

## 9. `reconciliation_log`

| Column | Type | Notes |
|---|---|---|
| id | UUID | PK |
| run_id | UUID | NOT NULL |
| transaction_id | UUID | FK → transactions(id) |
| internal_state | VARCHAR(30) | |
| gateway_state | VARCHAR(30) | |
| discrepancy_type | VARCHAR(50) | |
| resolution | VARCHAR(50) | |
| created_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |

Indexes: `run_id`, `transaction_id`, `discrepancy_type`.

## 10. `refunds`

| Column | Type | Notes |
|---|---|---|
| id | UUID | PK |
| transaction_id | UUID | NOT NULL, FK → transactions(id) |
| gateway_refund_id | VARCHAR(255) | |
| amount_paise | BIGINT | NOT NULL |
| state | VARCHAR(30) | **NOT NULL**, CHECK IN (REFUND_INITIATED/REFUNDED/PARTIALLY_REFUNDED/REFUND_FAILED), no default — app must always supply it explicitly |
| reason | TEXT | |
| created_at, updated_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |

Indexes: `transaction_id`, `gateway_refund_id`, `state`.

## 11. `gateway_config`

| Column | Type | Notes |
|---|---|---|
| gateway | VARCHAR(50) | PK |
| display_name | VARCHAR(100) | |
| enabled | BOOLEAN | NOT NULL DEFAULT true |
| supported_payment_methods | JSONB | list of strings |
| cost_percent | NUMERIC(5,4) | |
| cost_fixed_paise | BIGINT | |
| circuit_breaker_failure_threshold | INTEGER | NOT NULL DEFAULT 5 |
| circuit_breaker_timeout_seconds | INTEGER | NOT NULL DEFAULT 30 |
| circuit_breaker_half_open_test_count | INTEGER | NOT NULL DEFAULT 1 |
| updated_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |

## 12. `routing_config`

| Column | Type | Notes |
|---|---|---|
| config_key | VARCHAR(50) | PK |
| weight_success_rate | NUMERIC(4,3) | NOT NULL DEFAULT 0.35 |
| weight_latency | NUMERIC(4,3) | NOT NULL DEFAULT 0.20 |
| weight_cost | NUMERIC(4,3) | NOT NULL DEFAULT 0.20 |
| weight_health | NUMERIC(4,3) | NOT NULL DEFAULT 0.15 |
| weight_fit | NUMERIC(4,3) | NOT NULL DEFAULT 0.10 |
| updated_at | TIMESTAMPTZ | NOT NULL DEFAULT NOW() |

CHECK constraint: all five weights `>= 0`, and their sum `= 1.000` exactly
(safe because `NUMERIC` is exact fixed-point, not floating point — no
rounding-error risk). Directly guards against reintroducing the kind of
weight inconsistency found as Error #5 in `docs/errors-found.md`.

## Status

This is documentation only. Two Alembic migrations exist on disk but
**neither has been applied**:
- `729c4f4a4d44_initial_schema.py` — the 12 tables above, including the
  `currency` CHECK constraint, `refunds.state` NOT NULL, `webhook_queue`'s
  `transaction_id` FK, the partial unique index on `gateway_routes`, and
  the `routing_config` weights CHECK constraint.
- `6b8f3a667d11_audit_log_protection_trigger.py` — adds a trigger blocking
  `UPDATE`/`DELETE` on `transaction_state_log` and `processed_webhook_events`.

**Resolved:** a unique index on `transactions (merchant_id,
merchant_order_id)` has been added — confirmed business rule: strict
uniqueness, retries must use a new order id.

See `docs/architecture.md` Section 6 for the reasoning behind the currency
constraint, audit protection, idempotency pattern, and PII redaction
requirements, and `docs/database-permissions.md` for the (still deferred)
`payment_app` least-privilege role.
