# Payment Outcome Handling — Consolidated Design Proposal

**Status: proposal, not implemented.** This document synthesizes
`docs/payment-outcome-handling.md` (policy) and
`docs/provider-behavior-research.md` (evidence) into one coherent design,
incorporating the 5 decisions you accepted in review. It does not replace
either source document — both remain the detailed record; this is the
consolidated view for moving toward implementation. Neither source
document was modified to produce this one.

**How to read this document** — three distinct kinds of claim, kept
visually separate throughout:
- **[DOCUMENTED FACT]** — traceable to a specific provider's official
  documentation, as already established in `docs/provider-behavior-research.md`.
  Not re-researched here; cited back to its source.
- **[EXISTING PROJECT DECISION]** — already decided in a prior,
  explicitly-approved round (either implemented in code — Phases 1–3 — or
  accepted as policy in `docs/payment-outcome-handling.md`). Not open for
  silent revision here.
- **[PROPOSED]** — new in this document: a synthesis, reorganization, or
  design choice being put forward for your review. Everything under
  Sections 2, 3, and 5 that isn't explicitly tagged otherwise is proposed.

**The five decisions you accepted, carried forward as binding constraints
on everything below:**
1. PayU's status table is not confirmed exhaustive → the safety fallback
   for unrecognized statuses is preserved, not removed.
2. Razorpay's exact rate limits remain unverified → polling configuration
   stays adjustable; no limit is invented.
3. UPI-specific behavior remains deferred until an integration is selected.
4. An unknown outcome must never be automatically treated as a confirmed
   failure.
5. A timeout or exhausted polling deadline does not prove a payment failed.

---

## 1. Outcome classification

**[PROPOSED]** The prior document's six categories (Sections 2.1–2.6 of
`docs/payment-outcome-handling.md`) are consolidated here into the five
you requested. This is a regrouping for a cleaner adapter-facing
vocabulary, not a reversal of any prior decision — the mapping is shown
explicitly so nothing is silently lost:

| New category (this document) | Maps from (`payment-outcome-handling.md`) |
|---|---|
| Confirmed success | 2.1 Confirmed payment success |
| Confirmed failure | 2.2 Confirmed payment decline or failure |
| Pending or processing | 2.3 Request timeout, 2.4 Connection loss/no response, 2.5 HTTP 5xx, **plus** any response explicitly carrying a documented in-flight status value |
| Ambiguous or unknown | 2.6 Ambiguous or conflicting provider status |
| Unrecognized provider response | **New** — not a category in the prior document; added per decision #1 and provider-research Section 7 item 3 (see below) |

### 1.1 Confirmed success

**Meaning:** we have direct evidence money moved and the provider
considers the transaction complete (or at least debited, per the PayU
`auth` nuance below).

**Evidence needed:** a direct synchronous API response explicitly
indicating success, or a verified webhook whose amount/currency/
transaction-id match our records.

**Provider examples, [DOCUMENTED FACT]:** Razorpay `authorized`/`captured`;
PayU `auth` (debited, not yet captured — still counts as money-moved per
provider-research Section 3.1) and `captured`.

**Idempotency / state machine:** `complete()`; transition to `AUTHORISED`/
`CAPTURED`.

### 1.2 Confirmed failure

**Meaning:** we have direct evidence no money moved and the provider
considers the matter final.

**Evidence needed:** a direct synchronous API response or verified
webhook explicitly reporting a clean decline — not a connection error,
not a 5xx, not a timeout.

**Provider examples, [DOCUMENTED FACT]:** Razorpay `failed`; PayU
`userCancelled`, `bounced`, `failed` (per provider-research Section 3.1 —
noting `bounced` conflates two distinct causes, customer intent vs.
connectivity, which PayU's own status does not separate).

**Idempotency / state machine:** `fail()`; transition to `AUTH_FAILED`.
**Being classified as Confirmed failure is necessary but not sufficient
to permit a new payment-creation attempt** — see the revised Section 2
below. Classification (what happened) and retry authorization (what we
do next) are deliberately kept as two separate questions, not one.

### 1.3 Pending or processing

**Meaning:** the operation is understood to still be in flight, either
because the provider explicitly said so, or because we have no answer yet
and haven't exhausted our attempt to get one.

**Evidence needed:** either (a) a documented in-flight status value from
the provider, or (b) the absence of any response within our own
configured timeout, a connection failure, or an HTTP 5xx — none of which
constitute evidence of failure, per decisions #4 and #5.

**Provider examples, [DOCUMENTED FACT]:** PayU `initiated`, `in progress`
(explicit pending values, provider-research Section 3.1); PayU's own
documented example of a Net Banking `pending` transaction later resolving
to `captured` or `failed` within T+2 — a concrete, provider-confirmed
instance of exactly this category's premise. Razorpay has **no documented
`pending` value for standard payments** [DOCUMENTED FACT] — a
Razorpay payment that hasn't resolved presents as either a timeout/no-
response condition or stays `created`, not a named "pending" status.

**Idempotency / state machine:** no `fail()`, no `complete()`. Idempotency
key stays `PROCESSING`; transaction state unchanged. This is the category
a synchronous verification attempt (Section 4) tries to move out of.

### 1.4 Ambiguous or unknown

**Meaning:** we tried to resolve the outcome and couldn't — either the
verification query itself was inconclusive, timed out, or returned
something that conflicts with another source (e.g. synchronous API said
one thing, a webhook later says another).

**Evidence needed:** this category is reached *after* an attempt to
resolve things, not instead of one.

**Idempotency / state machine:** no `fail()`, no `complete()`. Logged to
`reconciliation_log` with a `discrepancy_type`; transaction state
unchanged pending review. **[EXISTING PROJECT DECISION]**, matching the
PDF's FS-11 "requires human review" requirement.

### 1.5 Unrecognized provider response

**Meaning:** the provider returned a status value our adapter's mapping
table doesn't contain at all — distinct from "ambiguous" in root cause
(a genuine gap in our own mapping, not conflicting signals from sources
we do understand), but **identical in required handling**: treat as
unresolved, never as success or failure.

**Why this category exists, [PROPOSED], directly implementing decision
#1:** `docs/provider-behavior-research.md` Section 3.1 explicitly flagged
that PayU's documented status table "wasn't independently confirmed
field-by-field" as exhaustive, and Section 7 item 3 recommended an
explicit "unrecognized status → treat as Ambiguous" fallback rather than
assuming the table is complete. This category makes that fallback a named,
first-class outcome instead of silently folding it into category 1.4 — so
that a future adapter implementer has an explicit, visible code path to
write (and a future reviewer has something explicit to check was written)
rather than an implicit assumption that might get missed.

**Idempotency / state machine:** identical to 1.4 — logged, unresolved,
no `fail()`/`complete()`. The distinction from 1.4 matters for
*monitoring/alerting* design later (an unrecognized-response spike
usually means "our mapping table needs an update," while an
ambiguous-conflict spike usually means "a specific transaction needs
investigation") — not for the immediate safety behavior, which is the
same for both.

---

## 2. Safe retry and failover rules — revised per required safety refinement

**[PROPOSED — this section supersedes the single-condition rule from the
previous version of this document ("only Confirmed failure permits
retry"). That rule is now understood to have been too coarse: being
classified as Confirmed failure establishes only that no charge occurred
— it does not, by itself, establish that attempting again is safe.]**

### 2.0 The three-condition retry gate

A new payment-creation attempt (whether against the same gateway or a
different one) is permitted **only when all three hold**:

1. **The previous attempt is confirmed not to have resulted in a
   successful charge.** This is exactly the Section 1.2 "Confirmed
   failure" classification — necessary, but (per conditions 2–3) not
   sufficient on its own.
2. **The failure is explicitly classified as safe to retry.** Not every
   confirmed decline is the same kind of "confirmed." A clean,
   synchronous decline (e.g. a documented "insufficient funds" error
   code) is a strong signal. A status derived from the provider's *own*
   later reconciliation is a weaker one — **[DOCUMENTED FACT]** PayU's
   own `autoRefund` status (provider-research Section 3.1) exists
   specifically because PayU's own reconciliation process sometimes
   discovers that a transaction it had previously marked otherwise was
   actually successful. That a provider documents a mechanism for
   *revising its own prior "confirmed" signals* is direct evidence that
   "confirmed" is not a single uniform guarantee level across all
   decline reasons, even from the same provider. Condition 2 exists to
   prevent treating every decline reason as equally final.
3. **The retry is consistent with the provider's documented behavior and
   this project's own idempotency protections.** E.g. **[documented gap,
   requires verification]** PayU's behavior when a `txnid` from a
   *failed* attempt is reused is not documented (provider-research
   Section 7, item 2) — until that's confirmed, a PayU retry cannot be
   said to satisfy condition 3, regardless of how clean the original
   decline looked.

**If any of the three cannot be established from the available
evidence, no new payment-creation attempt is authorized.** Per your
instruction, this is enforced even though the underlying event may still
be correctly *classified* as Confirmed failure (condition 1 can be true
on its own) — classification and retry authorization are two separate
questions, and an unmet condition 2 or 3 blocks the *action* without
requiring the *classification* to be rewritten as something it isn't.
Practically: the transaction stays at `AUTH_FAILED` (or whichever state
condition 1 already resolved it to, via `fail()`) — it is **not** pushed
back into `AUTH_INITIATED`/`PROCESSING` — but no code path is authorized
to initiate a new charge attempt against it until the blocking condition
is resolved (which, for condition 3's PayU gap specifically, is a
research task, not an engineering one).

### 2.1 Updated decision table

| Category | New payment attempt (retry or switch)? | Retry the status query? |
|---|---|---|
| Confirmed success | No — nothing to retry; idempotent cache returns the result | N/A |
| Confirmed failure | **Only if all three conditions in 2.0 hold** — not automatic | N/A |
| Pending or processing | **No** | Yes, within configured policy (Section 4) |
| Ambiguous or unknown | **No** | No — already attempted; escalate instead |
| Unrecognized provider response | **No** | No — same as ambiguous |

**Only "Confirmed failure," and only when conditions 2–3 are also
independently satisfied, permits a new payment-creation attempt.** Every
other category either hasn't finished (pending) or has already failed to
resolve through querying (ambiguous/unrecognized) — in neither case does
initiating a *new* charge attempt reduce uncertainty; it can only
compound it, per decision #4.

### 2.2 Case-by-case review

| Case | Classification | New payment-creation attempt permitted? |
|---|---|---|
| Explicitly confirmed decline (clean, synchronous, documented error code) | Confirmed failure | **Conditionally** — only if that specific decline reason is on the adapter's verified retry-safe list (condition 2) and condition 3 holds for that provider. Not an automatic yes. |
| Payment request timeout | Pending or processing | No |
| Connection lost after request sent | Pending or processing (escalates to Ambiguous if the status check itself is also unreachable) | No |
| Gateway HTTP 5xx response | Pending or processing — **[DOCUMENTED FACT]** matches Stripe's own "indeterminate" guidance (payment-outcome-handling.md Section 2.5) | No |
| Status query timeout | Pending or processing, while within the configured polling budget (Section 4); **Ambiguous or unknown** once that budget is exhausted | No |
| Status query returns "pending" | Pending or processing — **[DOCUMENTED FACT]** e.g. PayU `initiated`/`in progress` | No |
| Unrecognized provider status | Unrecognized provider response | No |
| Provider says "transaction not found" | **Ambiguous or unknown by default** — see reasoning below | No, unless verified otherwise per provider |
| Provider confirms success, but the response arrives late | **Confirmed success**, retroactively, once the late response/webhook is actually received and matched | N/A — it succeeded; no retry needed. (This is the scenario Section 1.3/Pending exists to protect: *if* policy was followed correctly, nothing was retried before this arrived, so there is nothing to reconcile.) |
| A retry receives an error after an earlier attempt had an ambiguous outcome | **Ambiguous or unknown** (remains or becomes this — the new error does not retroactively resolve the original ambiguity) | **No — and this case should itself be flagged for priority reconciliation review**, since by Section 2.0 a retry should never have been authorized against an unresolved prior attempt in the first place; its occurrence likely indicates either a policy violation or an implementation gap, not just an unresolved payment. |

**On "transaction not found," specifically:** this needed closer reasoning
than a simple classification because it is ambiguous evidence. A "not
found" response does not unambiguously mean "the gateway never received
this" — **[DOCUMENTED FACT]** Razorpay's own documented `BAD_REQUEST_ERROR`
"does not exist" response (provider-research Section 2.1) can *also* be
caused by a mode/account mismatch on our own side, i.e. our own bug in
how the query was made, not evidence that nothing happened at the gateway.
Until a specific provider's documentation is verified to confirm "not
found" means *only* "never received/processed," this case defaults to
**Ambiguous or unknown**, not Confirmed failure — treating it as a
confirmed failure would violate condition 1 of the retry gate (it isn't
actually confirmed that no charge occurred; it's only confirmed that
*this particular query* didn't find a record, which has more than one
possible cause).

### 2.3 Retrying a status query vs. retrying payment creation — explicitly distinguished

These are different operations with different risk profiles, and conflating
them is exactly the mistake decision #5 exists to prevent:

- **Retrying a status query (`check_status()`)** is a **read-only
  operation**. Calling it again carries no risk of creating a duplicate
  charge — at worst it's wasted API quota (relevant given decision #2:
  Razorpay's rate limits are unverified, so query retries must themselves
  be bounded by the configurable policy in Section 4, not retried
  unboundedly).
- **Retrying payment creation** is **not** read-only — it is the
  operation this entire document exists to gate. It is only permitted
  after **all three conditions in Section 2.0** hold — Confirmed failure
  alone (condition 1) is not enough — and even then must go through this
  project's own `IdempotencyService` (already implemented, Phase 3),
  which itself only allows a retry when the prior attempt's idempotency
  key was explicitly marked `FAILED` via a confirmed-failure `fail()`
  call — never merely because a status query attempt was exhausted.
- **The chain that must never be allowed to form:** "status query timed
  out" → "treat as failure" → "retry payment creation." Each arrow in
  that chain is individually forbidden (query timeout ≠ failure, per
  decision #5; a bare Confirmed-failure classification ≠ automatic retry
  authorization, per the Section 2.0 refinement) — stated together here
  because the failure mode this document most needs to prevent is exactly
  this chain forming through small, individually-reasonable-looking steps.

---

## 3. Verification workflow

**[PROPOSED, consolidating `docs/payment-outcome-handling.md` Section 6]**

```
Payment operation sent
        │
        ▼
  Response received? ──No──► Timeout / connection loss / 5xx
        │ Yes                        │
        ▼                            ▼
  Confirmed success/failure?   [Pending or processing]
        │ Yes          │ No               │
        ▼              ▼                  ▼
     (done,      Pending/        Synchronous verification loop
    Section 1)   Processing      (check_status(), per configured
                                  interval/max-attempts/deadline —
                                  decision #2: numbers not invented)
                                          │
                        ┌─────────────────┼─────────────────┐
                        ▼                 ▼                 ▼
                  Confirmed exit    Deadline reached   Unrecognized/
                  (success/failure)  within policy      conflicting
                        │                 │                 │
                        ▼                 ▼                 ▼
                  (done, Section 1)  Hand off to      [Ambiguous /
                                     background         Unrecognized]
                                     verification/      → same handoff
                                     reconciliation
                                     (NOT YET DESIGNED
                                      OR BUILT)
```

- **Synchronous verification** is the `check_status()` polling loop
  attempted within the request's own lifetime, bounded by configuration
  (interval, maximum attempts, overall deadline — all adjustable, per
  decision #2, with no values set in this document, matching the prior
  "configurable, not hard-coded" policy).
- **Escalation to background verification/reconciliation** happens when
  synchronous verification's deadline is reached without a confirmed
  result, or when a query itself returns something ambiguous/
  unrecognized. **[EXISTING PROJECT DECISION, decision #5]** reaching the
  deadline is a handoff point, not a verdict — the transaction's state
  and idempotency key are left exactly as described in Section 1.3/1.4/1.5,
  never auto-resolved to failure.
- **[PROPOSED, explicitly flagged per your instruction] The background
  verification/reconciliation process itself does not exist yet.** This
  workflow repeatedly hands cases to it, the same way
  `docs/payment-outcome-handling.md` already did — this document does not
  change that status. The `reconciliation_log` table exists
  (`docs/database-schema.md`), and the PDF's A5.5 describes the intended
  *purpose* of such an engine, but no code implements it. Building this
  workflow diagram does not assume otherwise; every box after "Hand off"
  is explicitly unbuilt.

---

## 4. Gateway adapter interface (conceptual proposal — not implemented)

**[PROPOSED]** Carried forward from `docs/payment-outcome-handling.md`
Section 7 with one addition: an explicit response-normalization step that
makes the Section 1.5 "unrecognized response" category concrete. Shown in
Python, matching this project's existing stack (FastAPI/SQLAlchemy), using
`typing.Protocol` for the interface shape — **illustrative only, no file
is being created for this.**

```python
# ILLUSTRATIVE ONLY — not implemented, no file created.

from enum import Enum
from typing import Protocol, Any


class OutcomeCategory(str, Enum):
    CONFIRMED_SUCCESS = "confirmed_success"
    CONFIRMED_FAILURE = "confirmed_failure"
    PENDING_OR_PROCESSING = "pending_or_processing"
    AMBIGUOUS_OR_UNKNOWN = "ambiguous_or_unknown"
    UNRECOGNIZED_PROVIDER_RESPONSE = "unrecognized_provider_response"
    # All five Section 1 categories are representable as distinct,
    # named values -- in particular, AMBIGUOUS_OR_UNKNOWN and
    # UNRECOGNIZED_PROVIDER_RESPONSE are first-class members, not a
    # shared "error"/None fallback -- so "we don't know" is never
    # conflated with "it failed" at the type level, not just in prose.


class RetrySafety(str, Enum):
    """Only meaningful when category == CONFIRMED_FAILURE. Encodes the
    Section 2.0 three-condition gate directly, so 'confirmed failure'
    can never be read by calling code as implicitly meaning 'retry OK'.
    """
    SAFE_TO_RETRY = "safe_to_retry"              # all 3 conditions in
                                                   # Section 2.0 verified
    NOT_SAFE_OR_UNVERIFIED = "not_safe_or_unverified"  # default


class GatewayStatusResult(Protocol):
    category: OutcomeCategory
    retry_safety: RetrySafety | None  # None when category != CONFIRMED_FAILURE;
                                       # defaults to NOT_SAFE_OR_UNVERIFIED
                                       # otherwise -- an adapter must
                                       # actively opt a specific, verified
                                       # decline reason INTO SAFE_TO_RETRY,
                                       # never the reverse
    raw_provider_status: str        # untouched, for audit/debugging
    gateway_reference: str | None
    amount_paise: int | None        # for the amount-match check already
                                     # required by docs/architecture.md
                                     # Section 6.4 (C4 "Webhook Replay Fraud")


class PaymentGatewayAdapter(Protocol):
    def authorize(self, request: "PaymentRequest") -> "GatewayResponse": ...
    def capture(self, gateway_reference: str, amount_paise: int) -> "GatewayResponse": ...
    def refund(self, gateway_reference: str, amount_paise: int) -> "GatewayResponse": ...

    def check_status(
        self, gateway_reference: str | None, merchant_reference: str | None
    ) -> GatewayStatusResult:
        """The dedicated verification operation every 'must query before
        acting further' case in Section 2 calls. Takes whichever
        identifier this specific provider supports looking up by —
        provider-research Section 5 already shows this varies (Razorpay:
        its own payment id; PayU v1: merchant txnId; PayU v2: v2 txnId).
        """
        ...

    def _normalize_status(self, raw_status: str) -> OutcomeCategory:
        """Maps this provider's own status vocabulary into the five
        categories in Section 1. MUST have an explicit default branch
        returning UNRECOGNIZED_PROVIDER_RESPONSE for any value not in
        this adapter's known mapping table — never a silent fallthrough
        to any other category. This is where decision #1 becomes code:
        the PayU status table (provider-research Section 3.1) is not
        confirmed exhaustive, so this function must not assume it is.
        """
        ...
```

**What stays inside each adapter:** request/response format,
authentication scheme, the `_normalize_status` mapping table itself (one
per provider, since Razorpay/PayU/UPI vocabularies don't overlap —
provider-research Section 5).

**What stays in the orchestration layer, not the adapter:** the polling
policy (Section 3), the decision to escalate to reconciliation, and all
retry/failover decisions (Section 2) — specifically including the
Section 2.0 gate check itself
(`category == CONFIRMED_FAILURE and retry_safety == SAFE_TO_RETRY`).
An adapter's job stops at reporting a normalized fact (including, for a
confirmed failure, whether *it* can vouch for that specific decline
reason as retry-safe); the orchestrator is the only place that turns
that fact into a decision. This is what lets Section 2's rules be
enforced in exactly one place rather than re-implemented, and possibly
inconsistently, inside each adapter.

**Nothing here is implemented.** No file was created; this is markdown
illustrating a proposed shape for your review, per your explicit
instruction.

---

## 5. Additional safety confirmations

Per your explicit review checklist — each confirmed directly against this
document's own design, not just by reference to the source documents:

**Status-query retries remain distinct from payment-creation retries.**
Confirmed in Section 2.3: the two are structurally different operations
in the proposed interface (`check_status()` vs. `authorize()`), governed
by different rules (polling budget vs. the Section 2.0 three-condition
gate), and Section 2.3 names the specific forbidden chain ("query
timeout → treated as failure → payment retried") that conflating them
would produce.

**An `OPEN` circuit breaker does not turn an unknown outcome into a
failure.** **[EXISTING PROJECT DECISION, carried forward unchanged from
`docs/payment-outcome-handling.md` Section 8]** — restated here explicitly
so this document is self-contained on the point: an `OPEN` breaker is an
operational signal about a gateway's recent failure rate, not evidence
about any specific transaction's outcome. Nothing in this document's
`OutcomeCategory`/`RetrySafety` design allows breaker state to influence
either value — a transaction affected by an `OPEN` breaker that cannot be
queried stays `AMBIGUOUS_OR_UNKNOWN` (Section 1.4), never
`CONFIRMED_FAILURE`, and therefore can never reach `RetrySafety.SAFE_TO_RETRY`
by construction (that field is only meaningful when
`category == CONFIRMED_FAILURE`, per Section 4).

**Idempotency-key expiration cannot make an unresolved payment eligible
for a duplicate charge.** **[EXISTING PROJECT DECISION, carried forward
unchanged from `docs/payment-outcome-handling.md` Section 9]** —
restated here explicitly: local `idempotency_keys.expires_at` is
bookkeeping for *our own* duplicate-request detection table, not a
safety mechanism for the underlying transaction. Nothing in this
document's retry gate (Section 2.0) treats key expiry as satisfying any
of the three conditions — in particular, expiry establishes none of
"confirmed not successful" (condition 1), "classified safe to retry"
(condition 2), or "consistent with documented behavior" (condition 3).
An expired local key followed by a client's genuinely new request (new
idempotency key) does not change the *prior* transaction's outcome
classification — it would only be a *new*, independent transaction
attempt, which is subject to the same gate on its own merits, not a
retry of the old one. The unresolved cleanup/recovery policy for
stuck-and-expired local rows remains open (see Section 6, carried from
`docs/provider-behavior-research.md`).

**The adapter interface can represent unknown and unrecognized outcomes
explicitly.** Confirmed in Section 4: `AMBIGUOUS_OR_UNKNOWN` and
`UNRECOGNIZED_PROVIDER_RESPONSE` are distinct, named members of
`OutcomeCategory` — not a shared `None`/error fallback, and not merged
into `CONFIRMED_FAILURE` under any code path. `_normalize_status`'s
contract requires an explicit default branch returning
`UNRECOGNIZED_PROVIDER_RESPONSE`, making "I don't recognize this
provider response" a representable, intentional outcome rather than an
unhandled case that happens to fall through into something else.

## 6. Unresolved decisions

Carried forward from `docs/provider-behavior-research.md` Section 7,
restated here as the blocking subset most relevant to beginning
implementation of the interface above, plus the items your task
explicitly named:

| Decision | Status | Why it matters here |
|---|---|---|
| **PayU API selection** (v1 legacy vs. v2) | Open — comparison exists (provider-research Section 3), no recommendation made; insufficient evidence to choose, per that document's own standard | Determines the PayU adapter's `authorize()`/`check_status()` request shape and auth scheme |
| **Razorpay exact rate limits** | Confirmed unverifiable from official docs (provider-research Section 2.1) | Section 3's polling policy must stay conservative/configurable rather than tuned to a real number — **decision #2, explicitly preserved, not revisited here** |
| **UPI integration selection** | Explicitly deferred (provider-research Section 4) | Blocks writing a UPI adapter at all — nothing in Section 4 of this document can be implemented for UPI until this is chosen |
| **Background verification/reconciliation design** | Not designed, not built | Section 3's workflow diagram ends at a handoff into this; the handoff contract (what gets logged, what triggers pickup) is sketched by existing `reconciliation_log` schema but no process consumes it |
| Does Razorpay payment-creation support any idempotency mechanism? | Blocking (provider-research Section 7, item 1) | Determines whether the Razorpay adapter can rely on a second layer of duplicate-protection beyond this project's own `IdempotencyService`, or must assume none exists (current safe default) |
| PayU: does reusing a `txnid` from a *failed* attempt succeed or get rejected? | Blocking (provider-research Section 7, item 2) | Determines whether the PayU adapter's retry path (Section 2, condition 3) needs a fresh `txnid` per attempt |
| **New, introduced by this refinement:** which specific decline/failure reasons, per provider, qualify as `RetrySafety.SAFE_TO_RETRY` under condition 2 | **Blocking** — not previously identified as a research question, since the prior version of this document didn't distinguish decline-reason-level retry safety from the coarser category-level classification | Without this, no adapter can set `SAFE_TO_RETRY` for *any* decline reason with evidence rather than assumption — the safe default (`NOT_SAFE_OR_UNVERIFIED`) applies universally until each reason is individually verified, which is intentionally conservative but means no automated retry can happen yet for any provider |
| Do PayU's/Razorpay's error responses carry machine-readable codes suitable for `_normalize_status`? | Blocking (provider-research Section 7, item 7) | Needed to implement the mapping function in Section 4 without brittle string-matching against prose error text |
| Is the PayU status table (Section 1.3/1.5 evidence) exhaustive? | **Not blocking** — safety fallback (Section 1.5) makes it safe to proceed without this being resolved, per decision #1 | Explicitly the point of adding the "Unrecognized provider response" category |

---

## Summary

This proposal consolidates the prior policy document and research
findings into: a five-category outcome taxonomy (with an explicit
mapping back to the original six, and one genuinely new category —
"Unrecognized provider response" — added specifically to make decision
#1's safety fallback a first-class, visible code path); **a revised
retry/failover rule requiring three independently-satisfied conditions
before any new payment-creation attempt** (confirmed non-success,
explicit retry-safety classification, and consistency with provider and
idempotency guarantees) — replacing the earlier, too-permissive rule that
treated any Confirmed failure as automatically retry-eligible, and adding
a worked review of 10 specific cases including the one this refinement
most directly targets ("a retry receives an error after an earlier
attempt had an ambiguous outcome"); a verification workflow distinguishing
synchronous polling (configurable, per decision #2) from escalation to a
background reconciliation process that is explicitly flagged as **not yet
built**; and a conceptual (not implemented) gateway adapter interface
extended with a `RetrySafety` field that encodes the new gate directly in
the type system, alongside the existing `_normalize_status()` mapping
point that never silently defaults an unrecognized value to a confirmed
outcome.

**Unresolved, in priority order:** four provider facts that block
confidently finishing the adapter design (Razorpay payment-creation
idempotency, PayU failed-txnid reuse behavior, machine-readable error
codes, and — new in this revision — which specific decline reasons per
provider qualify as retry-safe under condition 2), one deferred business
decision (UPI integration choice), and one not-yet-started design effort
(the background reconciliation process itself). Razorpay's rate limits
and the PayU status table's exhaustiveness are **not** blocking, by
design — decisions #1 and #2 already made them safe to defer. **Until
the retry-safety question is resolved per provider, the safe default
(`NOT_SAFE_OR_UNVERIFIED`) means no automated payment-creation retry is
actually authorized for any provider yet** — this is a deliberate,
conservative consequence of the refinement, not an oversight.

No application code, tests, database schema, or migrations were changed.
No real payment calls were made. No credentials were requested, printed,
or exposed. Neither `docs/payment-outcome-handling.md` nor
`docs/provider-behavior-research.md` was modified. Waiting for your
review before any further action.

---

## 7. Implementation status (addendum — automatic cross-gateway failover)

**Section 2.0's three-condition retry gate is now implemented as a
bounded, automatic failover mechanism in `app/api/payments.py`** (branch
`feature/payment-failover`), exactly per this document's own rules, with
no weakening of any of them:

- A `CONFIRMED_FAILURE` outcome may trigger **at most one** automatic
  retry against a different gateway (two total authorization attempts
  per payment-creation request, never more) — only when **all three**
  conditions still hold: (1) confirmed no charge occurred, (2)
  `GatewayResult.retry_safety == RetrySafety.SAFE_TO_RETRY`, and (3) the
  declining gateway's own provider-specific retry policy is
  independently verified safe (`app.gateways.base.FAILOVER_RETRY_POLICY_VERIFIED_GATEWAYS`).
- **Condition 2 remains unmet for every real gateway's ordinary decline.**
  No adapter's real decline path was changed to set `SAFE_TO_RETRY` — the
  conclusion two paragraphs above ("no automated payment-creation retry
  is actually authorized for any provider yet") is still literally true
  for real provider traffic. The only path that ever produces
  `SAFE_TO_RETRY` is a new, explicitly-named, MOCK-ONLY test scenario
  (`X-Mock-Response: decline_retryable_mock_only`), built solely to
  exercise the orchestration mechanism itself in automated tests — see
  `app/gateways/base.py`'s docstring for that response value and
  `tests/test_payment_failover.py` for the exercised scenarios. **This is
  not evidence about any real provider's retry safety and must not be
  read as such.**
- **PayU is excluded from condition 3 by name**, per the still-unresolved
  "PayU failed-txnid reuse behavior" item in this section's own
  unresolved-questions list above — a PayU decline never fails over,
  regardless of what `RetrySafety` it reports, including the mock-only
  test scenario.
- Ambiguous/pending/unrecognized outcomes (Section 2.1's decision table)
  are **never** failover candidates — unchanged, and covered by a
  dedicated regression-guard test.
- No database schema or migration change was needed: the failover
  attempt reuses the pre-existing `AUTH_FAILED -> ROUTE_SELECTED ->
  AUTH_INITIATED` transitions and the same idempotency key/lifecycle as
  the original attempt. One real, pre-existing schema constraint was
  discovered along the way: `gateway_routes` has a partial unique index
  allowing at most one `selected=True` row *ever* per transaction
  (`ix_gateway_routes_one_selected_per_transaction`), which does not fit
  a second, successful routing event for the same transaction. Per the
  no-schema-changes restriction, this was not altered — the failover's
  routing call still records every candidate it scored, with
  `persist_as_selected=False`, and the authoritative record of which
  gateway a failover attempt actually used is the corresponding
  `ROUTE_SELECTED` entry in `transaction_state_log`, not a second
  `gateway_routes` "selected" flag. See `app/services/router.py`'s
  `select()` docstring.
- **The PDF's "under 2 seconds" target is demonstrated for the mock,
  in-process orchestration overhead** (a dedicated local test asserts
  the full two-attempt chain completes in well under 2 seconds against
  the mock adapters and a local test database). **Separately, one real
  Docker end-to-end run was performed** against the live `app`/`worker`/
  `postgres` Compose stack: a real HTTP request (`curl`), razorpay's
  retry-safe mock decline followed by a UPI success, two authorization
  attempts, final state `AUTHORISED`, HTTP 201, in **0.5588 seconds
  total request time** (`curl -w "%{time_total}"`). This is ONE measured
  run under that specific local condition — it demonstrates the target
  was met under that condition. It is NOT a statistical guarantee (one
  sample, no load, no injected latency), NOT a claim about real-provider
  network-call performance, and NOT a claim about any real gateway's
  retry safety (the decline was the named, mock-only test scenario, not
  a real adapter decline). Repeated runs and/or a k6-style benchmark
  would be needed before claiming more than this.
