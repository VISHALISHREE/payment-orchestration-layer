# Transaction State Machine

All content in this document reflects the state machine as specified in
`493556A_Payment_Orchestration_Layer.pdf`, Section A2 ("Transaction State
Machine Design"), reproduced accurately. No states have been added or removed.

## 1. Why a state machine, in plain language

Imagine a payment's status was just a plain text column you could set to
anything, any time. A bug somewhere could jump a payment straight from
"just created" to "refunded" — even though it was never actually paid for.
That would be a real financial record showing a refund for money that was
never collected.

A **state machine** prevents this by only allowing specific, pre-approved
moves. A payment can only go from `CREATED` to `ROUTE_SELECTED` or
`ABANDONED` — nothing else. Any other attempted move is rejected outright,
before it ever touches the database, and the rejected attempt itself gets
logged (see Section 4 below, FS-15).

## 2. The 12 required states

| State | Description | Valid Incoming Events | Valid Outgoing Events |
|---|---|---|---|
| `CREATED` | Transaction record initialised, no gateway interaction yet | New payment request | `ROUTE_SELECTED`, `ABANDONED` |
| `ROUTE_SELECTED` | Gateway chosen by routing algorithm | Router decision | `AUTH_INITIATED`, `ROUTE_FAILED` |
| `AUTH_INITIATED` | Authorisation request sent to gateway | Gateway API call made | `AUTHORISED`, `AUTH_FAILED`, `AUTH_TIMEOUT` |
| `AUTHORISED` | Gateway confirmed authorisation hold | Gateway auth success callback/response | `CAPTURE_INITIATED`, `VOID_INITIATED`, `AUTH_EXPIRED` |
| `AUTH_FAILED` | Gateway declined the authorisation | Gateway decline response | `ROUTE_SELECTED` (retry), `FAILED` |
| `CAPTURE_INITIATED` | Capture request sent to gateway | Merchant capture trigger | `CAPTURED`, `CAPTURE_FAILED`, `PARTIALLY_CAPTURED` |
| `CAPTURED` | Funds successfully transferred | Gateway capture confirmation | `REFUND_INITIATED`, `SETTLED` |
| `PARTIALLY_CAPTURED` | Partial amount captured | Gateway partial capture confirmation | `CAPTURE_INITIATED` (remainder), `REFUND_INITIATED`, `SETTLED` |
| `CAPTURE_FAILED` | Capture attempt failed after auth | Gateway capture error | `CAPTURE_INITIATED` (retry), `VOID_INITIATED` |
| `REFUND_INITIATED` | Refund request submitted to gateway | Merchant refund trigger | `REFUNDED`, `PARTIALLY_REFUNDED`, `REFUND_FAILED` |
| `REFUNDED` | Full refund processed | Gateway refund confirmation | Terminal state |
| `FAILED` | Terminal failure — no recovery possible | Max retries exceeded or hard decline | Terminal state |

Additional states the PDF suggests considering (not all 12 required ones,
but recommended): `ABANDONED`, `VOID_INITIATED`, `VOIDED`, `AUTH_EXPIRED`,
`SETTLED`, `PARTIALLY_REFUNDED`, `REFUND_FAILED`, `DISPUTE_OPENED`,
`DISPUTE_RESOLVED`.

## 3. Mermaid diagram

**Corrected during Phase 2 implementation (see git/change history for
details) — three bugs in this diagram's earlier version were found and
fixed before writing `app/services/state_machine.py`, so the code and this
diagram now agree exactly:**
1. `AUTH_TIMEOUT` and `ROUTE_FAILED` were drawn as destination *states*, but
   neither is in the 21-state `CHECK` constraint already applied to the
   database. They are **event names**, not states — `AUTH_TIMEOUT` resolves
   to `AUTH_FAILED`; `ROUTE_FAILED` resolves to `FAILED`.
2. `VOID_INITIATED` had incoming edges but no outgoing edge at all. Added
   `VOID_INITIATED → VOIDED`.
3. `SETTLED → REFUND_INITIATED` was missing, even though failure scenario
   FS-08 explicitly requires it ("State transitions: SETTLED →
   REFUND_INITIATED → REFUNDED").

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> ROUTE_SELECTED : new payment routed
    CREATED --> ABANDONED : user drops off

    ROUTE_SELECTED --> AUTH_INITIATED : gateway API call made
    ROUTE_SELECTED --> FAILED : ROUTE_FAILED event (no healthy gateway)

    AUTH_INITIATED --> AUTHORISED : gateway auth success
    AUTH_INITIATED --> AUTH_FAILED : gateway decline
    AUTH_INITIATED --> AUTH_FAILED : AUTH_TIMEOUT event (no response)

    AUTHORISED --> CAPTURE_INITIATED : merchant captures
    AUTHORISED --> VOID_INITIATED : merchant voids
    AUTHORISED --> AUTH_EXPIRED : hold period elapses

    AUTH_FAILED --> ROUTE_SELECTED : retry on next gateway
    AUTH_FAILED --> FAILED : no more retries

    CAPTURE_INITIATED --> CAPTURED : gateway confirms full capture
    CAPTURE_INITIATED --> PARTIALLY_CAPTURED : gateway confirms partial capture
    CAPTURE_INITIATED --> CAPTURE_FAILED : gateway error

    CAPTURE_FAILED --> CAPTURE_INITIATED : retry
    CAPTURE_FAILED --> VOID_INITIATED : give up, void

    CAPTURED --> REFUND_INITIATED : merchant refunds
    CAPTURED --> SETTLED : gateway settles

    PARTIALLY_CAPTURED --> CAPTURE_INITIATED : capture remainder
    PARTIALLY_CAPTURED --> REFUND_INITIATED : merchant refunds
    PARTIALLY_CAPTURED --> SETTLED : gateway settles

    REFUND_INITIATED --> REFUNDED : full refund confirmed
    REFUND_INITIATED --> PARTIALLY_REFUNDED : partial refund confirmed
    REFUND_INITIATED --> REFUND_FAILED : refund attempt failed

    VOID_INITIATED --> VOIDED : gateway confirms void

    SETTLED --> REFUND_INITIATED : merchant refunds post-settlement (FS-08)

    REFUNDED --> [*]
    FAILED --> [*]
    VOIDED --> [*]
    ABANDONED --> [*]
    AUTH_EXPIRED --> [*]
    PARTIALLY_REFUNDED --> [*]
    REFUND_FAILED --> [*]
```

**Deliberately not wired in, to avoid inventing undocumented behavior:**
`DISPUTE_OPENED` and `DISPUTE_RESOLVED` are valid database values (allowed
by the `CHECK` constraint, per the PDF's "additional states to consider"
list) but have **zero transitions defined anywhere** — not in the original
PDF, not in this diagram. They are currently unreachable through
`TransactionStateMachine`. Similarly, `PARTIALLY_REFUNDED` and
`REFUND_FAILED` have no documented transitions *leading out* of them, so
they are treated as terminal for now. Both are flagged as open design
questions for whenever dispute/chargeback handling and partial-refund
follow-up are actually built.

## 4. Examples of invalid transitions (must be rejected)

| Attempted transition | Why it's rejected | Reference |
|---|---|---|
| `CREATED` → `REFUNDED` | Skips authorisation and capture entirely — there's nothing to refund. The classic bug this whole design prevents. | PDF Section A2.1 example; failure scenario FS-15 |
| `AUTH_INITIATED` → `CAPTURED` | Skips the `AUTHORISED` state — funds can't be captured before they're authorised. | Derived from the state table above |
| `FAILED` → `CAPTURE_INITIATED` | `FAILED` is a terminal state; nothing can happen after it. | PDF Section A2.2 |
| `CAPTURED` → `AUTH_INITIATED` | States don't move backwards — once funds are captured, you can't "re-authorise." | Derived from the state table above |

When an invalid transition is attempted, the correct behaviour (per FS-15) is:
1. Reject it with a clear `InvalidStateTransitionException`-style error.
2. Log the rejected attempt itself to the audit trail as a `REJECTED_TRANSITION`
   event — so even failed attempts are traceable.
3. Return a message to the caller listing which transitions *are* valid from
   the current state.

## 5. What the database enforces vs. what the application must enforce

This distinction matters, so it's spelled out explicitly:

- **Valid *states* — enforced by the database, today.** The `CHECK` constraint
  on `transactions.state` (see `migrations/versions/729c4f4a4d44_initial_schema.py`)
  restricts the column to exactly the 21 state names listed in Section 2
  above. Postgres will reject an `INSERT`/`UPDATE` that tries to set any
  other value, with zero application code involved.
- **Valid *transitions* — NOT enforced by the database. Application
  responsibility.** A `CHECK` constraint can only look at a single row's
  current values — it has no way to know what the state *was* before an
  `UPDATE`, so it structurally cannot block something like
  `CREATED → REFUNDED`. This is now enforced by the
  `TransactionStateMachine` service (`app/services/state_machine.py`,
  implemented in Phase 2) — **but only for code that goes through it.**
  Any code that updates `transactions.state` directly via raw SQL or a
  different code path would still bypass this protection entirely; the
  guarantee only holds as long as all state changes are routed through this
  one service.
- **Optional future hardening (not implemented, just noted as an option):**
  a database trigger that checks `OLD.state`/`NEW.state` against an
  allowed-pairs table could add a second line of defense even if the
  application layer has a bug. This is deliberately deferred — it adds real
  complexity for a safety net the application layer should already provide,
  and isn't required by the PDF.

## 6. Audit trail

Every transition — valid or rejected — is written to an **immutable**
`transaction_state_log` table (append-only, never updated or deleted). Per
the PDF (Section A2.3), each entry records: `id`, `transaction_id`,
`from_state`, `to_state`, `event`, `gateway_reference`, `gateway_response`
(PII redacted), `metadata`, `created_at`, `created_by`.

This table's schema has been reviewed and the migration file is written, but
**not yet applied** — no table exists in the database yet. A second,
also-unapplied migration (`6b8f3a667d11_audit_log_protection_trigger.py`)
adds a database trigger that rejects any `UPDATE`/`DELETE` on this table,
regardless of which database role attempts it. See `docs/architecture.md`
("Audit log protection") for the full design and its limitations.
