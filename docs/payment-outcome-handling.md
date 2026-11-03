# Payment Outcome Classification — Design Document

**Status: proposed design, not implemented.** This document exists to be
reviewed and agreed *before* any gateway routing, failover, or recovery
code is written. No application code, schema, or migration was touched to
produce it.

**How to read this document:** every claim is labeled one of:
- **[VERIFIED]** — stated directly by the provider's own official
  documentation, cited with a link.
- **[THIRD-PARTY]** — reported by a secondary source (community library,
  blog, another provider's docs used as a general pattern), not confirmed
  against the provider's own docs. Treated as a hint, not a guarantee.
- **[PROPOSED POLICY]** — a rule this project is choosing to adopt. Not a
  provider guarantee; our own design decision, open for your review.
- **[UNVERIFIED — NEEDS CONFIRMATION]** — a specific, important detail
  (e.g. an exact timing window) that secondary sources disagree on or that
  I could not confirm against an official source at all.

## 1. The core principle

An outcome is either **CONFIRMED** (we know, with evidence, whether money
moved) or **UNKNOWN** (we don't, regardless of *why* we don't). Every rule
in this document follows from one idea, stated plainly because it's the
one most often violated in real payment-system incidents (see
`docs/errors-found.md`'s and the case studies' recurring theme): **an
UNKNOWN outcome must never be treated as either a success or a failure
until it is resolved into one of those two states by evidence, not by
assumption.** [PROPOSED POLICY]

## 2. The six outcome categories

### 2.1 Confirmed payment success

- **Evidence needed:** a direct synchronous API response from the gateway
  explicitly indicating success, **or** a webhook whose signature has been
  verified and whose amount/currency/transaction-id match our records
  (per the Error-prevention design already in `docs/architecture.md`
  Section 6.4 and the C4 "Webhook Replay Fraud" case study).
- **Confirmed or unknown:** Confirmed.
- **Safe to retry the same operation:** N/A — nothing to retry. A
  duplicate request with the same idempotency key must return the cached
  result (already implemented, Phase 3).
- **Safe to switch gateways:** N/A — the payment is done.
- **Must query the gateway before acting further:** No.
- **Idempotency / state machine interaction:** Call `complete()`.
  Transition `AUTH_INITIATED → AUTHORISED` (or the capture equivalent).

### 2.2 Confirmed payment decline or failure

- **Evidence needed:** a direct synchronous API response, or a verified
  webhook, that explicitly reports a **clean decline** (e.g. "insufficient
  funds," "card declined," a well-formed error code the provider documents
  as final) — not a connection-level error, not an HTTP 5xx, not a timeout.
- **Confirmed or unknown:** Confirmed.
- **Safe to retry the same operation:** Yes — no charge occurred.
- **Safe to switch gateways:** Yes — this is exactly the failover case
  the PDF's routing design exists for.
- **Must query the gateway before acting further:** No — the decline
  response itself is the evidence.
- **Idempotency / state machine interaction:** Call `fail()`. Transition
  `AUTH_INITIATED → AUTH_FAILED`.

### 2.3 Request timeout

- **Evidence needed:** our own client gave up waiting after its configured
  timeout. We sent a request; we do not know if the gateway received it,
  processed it, or responded before we stopped listening.
- **Confirmed or unknown:** **Unknown.** [PROPOSED POLICY, but directly
  supported by provider guidance below]
- **Safe to retry the same operation directly:** **No**, not without a
  status check first.
- **Safe to switch gateways:** **No**, not without a status check first —
  switching gateways on an unconfirmed timeout risks a **second, separate
  charge at a different provider**, which is harder to detect and reconcile
  than retrying the same one.
- **Must query the gateway before acting further:** **Yes.**
- **Idempotency / state machine interaction:** Do **not** call `fail()`.
  Leave the idempotency key at `PROCESSING` and the transaction at
  `AUTH_INITIATED` until a status query resolves the outcome.

### 2.4 Connection loss / no response

- **Evidence needed:** none — by definition, we have no response at all
  (DNS failure, connection reset, socket error before any bytes came back).
- **Confirmed or unknown:** **Unknown**, and arguably *more* uncertain than
  a timeout — we may not even know whether our request left our network.
- **Safe to retry / switch gateways / must query first:** Same answers as
  2.3 (No / No / Yes) — if a status-check mechanism is reachable. If the
  gateway itself is unreachable for the status check too, this becomes a
  **2.6 Ambiguous** case requiring escalation, not a silent retry.
- **Idempotency / state machine interaction:** Same as 2.3 — no `fail()`,
  key stays `PROCESSING`.

### 2.5 HTTP 5xx response

- **Evidence needed:** the gateway *did* respond, but with a server-side
  error — meaning the gateway's own system had a problem **after**
  receiving our request, which is exactly the point at which it might have
  already started processing.
- **Confirmed or unknown:** **Unknown.** [VERIFIED for Stripe specifically]
  Stripe's own documentation states a 500 response is explicitly
  "indeterminate" — the operation might have produced side effects even
  though an error came back — and explicitly instructs *not* to retry with
  a new idempotency key until the original outcome is resolved via
  retrieving the object, the Dashboard, or webhooks. ([Stripe: Advanced
  error handling](https://docs.stripe.com/error-low-level?locale=en-US))
- **Safe to retry / switch gateways:** No / No, same reasoning as 2.3.
- **Must query before acting further:** Yes.
- **Idempotency / state machine interaction:** Same as 2.3.

### 2.6 Ambiguous or conflicting provider status

- **Evidence needed:** this is what happens *after* a status query, if the
  query itself returns something inconclusive, or if two sources disagree
  (e.g. the synchronous API said "failed" but a webhook later says
  "captured" — exactly the PDF's FS-06 "webhook arrives before/after API
  response" scenario and the C2 "Silent Settlement Leak" case study).
- **Confirmed or unknown:** Unknown, and specifically flagged as needing
  **human or reconciliation-engine review**, not another automated retry.
- **Safe to retry the same operation:** No.
- **Safe to switch gateways:** No.
- **Must query the gateway before acting further:** Already have — this
  category is reached *after* querying, when the query didn't resolve
  things. The next step is escalation, not another query loop.
- **Idempotency / state machine interaction:** Do not call `complete()` or
  `fail()`. [PROPOSED POLICY] Record the conflict in `reconciliation_log`
  (table already exists, per `docs/database-schema.md`) with a
  `discrepancy_type` describing the conflict, and leave the transaction
  state unchanged pending review — mirrors the PDF's own FS-11 requirement
  that a CAPTURED-vs-FAILED mismatch "requires human review," not an
  automatic refund or retry.

## 3. Gateway-specific verified behavior

| Gateway | What's actually verified | Source |
|---|---|---|
| **Stripe** | A 500 is explicitly indeterminate; don't retry with a new idempotency key until resolved via object retrieval/Dashboard/webhooks. Idempotency keys cache the response server-side (API v1) for a retention window (commonly cited as 24h, **[UNVERIFIED — NEEDS CONFIRMATION]** exact current retention policy). Reusing a key with different parameters is rejected. | [Stripe: Advanced error handling](https://docs.stripe.com/error-low-level?locale=en-US), [Stripe: Idempotent requests](https://docs.stripe.com/api/idempotent_requests?lang=curl) |
| **Razorpay** | For payments, if the bank never responds within ~10 minutes the Dashboard shows the payment as "Failed due to timeout" — **but Razorpay itself keeps polling the issuing bank afterward**, and a payment shown as failed **can still later become authorized**. Razorpay explicitly recommends checking payment status before retrying a timed-out payment, specifically to avoid double-charging. Orders move to an "attempted"/"paid" state that blocks further payment attempts once paid. | [Razorpay: Late Payment Authorisations](https://razorpay.com/docs/payments/payments/late-authorisation/) |
| **PayU** | PayU provides an official server-to-server **Verify Payment API** (`command=verify_payment`, legacy form-based, hash = `SHA-512(key\|command\|var1\|salt)`; also a newer v2/JSON variant) specifically documented for the case where "the transaction response is initiated from our end, but it does not reach you due to network issues." A separate **Check Payment API** exists keyed by PayU's own transaction id (`mihpayuID`) rather than the merchant's. | [PayU: Verify Payment API](https://docs.payu.in/docs/verify_payment_api), [PayU: v2 Verify Payment API](https://docs.payu.in/v2/reference/v2_verify_payment_api), [PayU: Check Payment API](https://docs.payu.in/reference/check_payment_api) |
| **UPI (NPCI)** | A timeout does not by itself confirm whether the issuing bank processed the debit. NPCI's own circular describes **"deemed approved"**: when no timely response arrives for certain reversal flows, the transaction is treated as approved by rule, even though the underlying status was unresolved — illustrating that NPCI's own system treats "no response" as fundamentally different from "declined." An older NPCI circular advises PSPs to send an online check-transaction message after a timeout. | [NPCI: UPI OC 45 — Solutions to reduce deemed approved transactions](https://www.npci.org.in/PDF/npci/upi/circular/2018/UPI%20OC%2045%20-%20Solutions%20to%20reduce%20deemed%20approved%20transaction.pdf) |

**Explicitly flagged as unverified, do not build against these numbers
without re-confirming:** the oft-cited "3 status checks within 2 hours,
first check after 45–90 seconds" UPI timing rule [THIRD-PARTY, could not
confirm against a current NPCI source]; Stripe's exact current idempotency
key retention window [THIRD-PARTY-adjacent — see Section 10].

### 3.1 PayU: legacy (v1) vs. v2 Verify Payment API

Researched directly per your request — findings below, with explicit
confidence labels. **Selection between the two remains pending**, per your
instruction; this is a comparison, not a decision.

| Dimension | v1 (legacy, form-based) | v2 (JSON) |
|---|---|---|
| Endpoint | POST to `postservice` (test/production host), `command=verify_payment` | POST to `/v3/transaction` — **[UNVERIFIED — NEEDS CONFIRMATION]** the production host itself is inconsistent across PayU's own pages (one page shows `info.payu.in`, another shows `api.payu.in`) |
| Identifier used | `var1` = merchant's own `txnId` | Body `txnId` = the id returned by the v2/payments API |
| Authentication | `hash` field = `SHA-512(key\|command\|var1\|salt)` [VERIFIED] | `Authorization` header: `hmac username="<merchant_key>", algorithm="sha512", headers="date", signature="<hash>"`, paired with a `Date` header (UTC, RFC-1123 format). Signature = `SHA-512(<body>|<date>|<merchant_secret>)` [VERIFIED] |
| Command signaling | `command=verify_payment` parameter in the request body | `Info-Command: verify_payment` HTTP header |
| When PayU says to call it | After a response doesn't reach you due to network issues | v2's own docs state you **must** call this after creating a v2 payment, since the creation response typically shows `PENDING` — i.e. v2 treats this as a required second step of the normal flow, not only an error-recovery path [VERIFIED] |
| Deprecation status | **[VERIFIED]** PayU's docs state v1 continues to be supported, with no disruption to existing integrations and no immediate migration required; v1 and v2 can run side by side during a transition | Newer; no evidence found that it's mandatory yet |
| Related, distinct API | — | A separate **Check Payment API** exists, keyed by PayU's own `mihpayuID` rather than the merchant's transaction id — not a replacement for Verify Payment, a different lookup key entirely [VERIFIED] |

Sources: [PayU v1 Verify Payment API](https://docs.payu.in/docs/verify_payment_api), [PayU v2 Verify Payment API](https://docs.payu.in/v2/reference/v2_verify_payment_api), [PayU v2 Authentication Header](https://docs.payu.in/v2/reference/v2_authentication_with_payu_apis), [PayU Check Payment API](https://docs.payu.in/reference/check_payment_api)

**Assumption vs. fact, stated plainly:** It is a *fact*, per PayU's own
pages, that both APIs currently exist and both are documented as
supported. It is *not* established which one this project should
integrate against — that remains an open implementation choice, not
something this research can resolve. No undocumented guarantee (e.g. a
specific SLA, a guaranteed response time, or an assumed future deprecation
of v1) is asserted here.

## 4. Decision table

| Category | Confirmed? | Retry same gateway? | Switch gateway? | Must query first? | Idempotency action | State machine action |
|---|---|---|---|---|---|---|
| Confirmed success | Yes | N/A | N/A | No | `complete()` | → `AUTHORISED`/`CAPTURED` |
| Confirmed decline | Yes | Yes | Yes | No | `fail()` | → `AUTH_FAILED` |
| Timeout | **No** | No | No | **Yes** | leave `PROCESSING` | no transition |
| Connection loss | **No** | No | No | **Yes** (if reachable) | leave `PROCESSING` | no transition |
| HTTP 5xx | **No** | No | No | **Yes** | leave `PROCESSING` | no transition |
| Ambiguous/conflicting | **No** | No | No | *(already did)* | leave `PROCESSING` | no transition; log to `reconciliation_log` |

## 5. Example scenarios

### 5.1 Clean decline, straightforward failover

Razorpay returns, synchronously, `{"status": "failed", "error_code": "BAD_REQUEST_ERROR", "error_description": "insufficient funds"}`. This is **2.2 Confirmed decline**. We call `fail()`, transition to `AUTH_FAILED`, and the router is free to select Stripe for the next attempt. No status query needed — the decline response *is* the evidence.

### 5.2 The critical case: payment succeeds at the gateway, but times out in our application

This is the scenario this document most needs to get right, and the one
real incidents (C1 "Diwali Sale Double Charge Disaster") are made of.

1. Transaction is in `AUTH_INITIATED`. We send an authorization request to
   Razorpay.
2. Razorpay receives it, successfully authorizes the payment on the
   issuing bank's side, and begins sending a response.
3. Our own HTTP client's timeout fires *before* that response arrives
   (slow network, our timeout set too aggressively, a dropped connection
   on the way back — the cause doesn't matter).
4. From our application's point of view, this looks **identical** to a
   case where Razorpay never processed anything at all. We have no way to
   distinguish "it succeeded and the response got lost" from "it never
   happened" using only the information available at this moment.
5. **What must NOT happen:** marking this `AUTH_FAILED` and calling
   `fail()`. **What must NOT happen:** immediately retrying on Razorpay
   or failing over to Stripe for the "same" payment. Either one risks a
   second, real charge for a payment that already succeeded.
6. **What must happen:** treat this as **2.3 Timeout** — Unknown. Query
   Razorpay's payment status (by `gateway_reference` if we have one, or
   by our own order reference) before taking any further action. Per
   Razorpay's own documented behavior (Section 3 above), the payment may
   even still be in-flight at the bank and only resolve later — which is
   exactly why Razorpay recommends subscribing to webhooks in addition to
   polling, rather than treating the absence of an immediate response as
   final.
7. If the status query confirms `authorized`/`captured`: treat as
   **2.1 Confirmed success** retroactively — call `complete()`, transition
   `AUTH_INITIATED → AUTHORISED` using the normal success path (the
   transaction's own current state, not the client's experience, is what
   the state machine cares about).
8. If the status query confirms a clean failure: treat as **2.2**.
9. If the status query is *itself* unreachable, times out, or returns
   something inconclusive: this becomes **2.6 Ambiguous** — log to
   `reconciliation_log` and stop automated action, consistent with the
   PDF's FS-11 "requires human review" requirement.

### 5.3 5xx during capture, later resolves cleanly

Capture request to PayU returns HTTP 502. Per **2.5**, this is Unknown,
not a confirmed failure. Per PayU's own documented Verify Payment API
(Section 3), the correct next step is a server-to-server verify call using
the transaction id we already hold — not an automatic retry of the capture
itself. If verify confirms the capture succeeded, proceed as 2.1; if it
confirms no capture occurred, proceed as 2.2 and retry.

## 6. Status-query policy [PROPOSED POLICY — resolves prior open question 1]

- **Configurable, not hard-coded:** polling interval, maximum attempt
  count, and overall deadline are each configuration values (mirroring how
  `routing_config`/`gateway_config` are already configurable tables per
  `docs/database-schema.md`, not constants baked into code). **[PROPOSED
  POLICY]** No specific numbers are set here — the UPI "3 checks in 2
  hours, first after 45-90 seconds" figure remains [THIRD-PARTY,
  unconfirmed against NPCI] and must not become a hard-coded default
  without separate verification.
- **What happens when the deadline expires:** the outcome is **preserved
  as unresolved**, not converted into a failure. **[PROPOSED POLICY,
  directly required by your instruction]** Concretely: the transaction
  stays at its current state (e.g. `AUTH_INITIATED`), the idempotency key
  stays `PROCESSING`, and the case is hand off to a background
  verification/reconciliation process — the same `reconciliation_log`
  mechanism already described in Section 2.6, which the PDF's own A5.5
  reconciliation engine design already anticipates (stale transactions
  stuck in `AUTH_INITIATED`/`CAPTURE_INITIATED` beyond an expected window
  are exactly what that engine polls for). The synchronous request path
  and the background reconciliation path are two different timeframes for
  the *same* underlying "query the gateway" action — polling deadline
  expiry is a handoff point between them, not a verdict.
- **Never a proof of failure:** reaching the max-attempts/deadline limit
  means "we could not get an answer in the synchronous window," full stop
  — it carries no information about whether the payment itself succeeded
  or failed. **[PROPOSED POLICY, your explicit instruction]**

## 7. Gateway adapter interface (documented only — not implemented)

**[PROPOSED POLICY]** This is an interface shape, for review. No code
exists yet; this section documents what Phase "Gateway Adapters" would
need to implement against, consistent with `docs/architecture.md`'s
existing adapter description (mock Razorpay/Stripe/PayU/UPI, Section 3).

```
PaymentGatewayAdapter (interface each gateway adapter implements)
├── authorize(request) -> GatewayResponse
├── capture(gateway_reference, amount) -> GatewayResponse
├── refund(gateway_reference, amount) -> GatewayResponse
└── check_status(gateway_reference | merchant_reference) -> GatewayStatusResult
                                                             ↑
                                        the dedicated verification operation
                                        this document has been building
                                        toward (Sections 2.3–2.6, 5.2, 5.3)
```

- **`check_status(...)`** is the operation every "must query before acting
  further" row in Section 4's decision table actually calls. It takes
  whichever identifier that specific gateway supports looking up by (this
  document's PayU research in Section 3.1 already shows this varies per
  gateway: v1 Verify Payment keys on the merchant's own `txnId`; the
  separate Check Payment API keys on PayU's own `mihpayuID` instead) and
  returns a `GatewayStatusResult` normalized to one of this document's six
  outcome categories.
- **What stays inside each adapter:** the gateway-specific request format,
  authentication scheme (e.g. PayU v1's `SHA-512(key|command|var1|salt)`
  vs. v2's HMAC header — Section 3.1), and the mapping from that gateway's
  own status vocabulary (Razorpay's "failed due to timeout," PayU's
  `PENDING`, etc.) into this document's six categories. A Razorpay
  timeout and a PayU timeout must both normalize to the same **2.3
  Timeout** category at the orchestration layer, even though each
  gateway's underlying response looks completely different.
- **What stays in the orchestration layer, NOT the adapter:** the polling
  policy from Section 6 (interval/attempts/deadline), the decision to
  escalate to reconciliation, and all routing/failover decisions (Section
  4's "switch gateway?" column). An adapter reports facts about one
  gateway; it does not decide what the orchestrator does with them. This
  separation is what lets Section 4's rules ("no switching on an unknown
  outcome") be enforced in exactly one place, rather than duplicated
  per-adapter.

## 8. OPEN circuit breaker and unknown outcomes [resolves prior open question 4]

**[PROPOSED POLICY]** An `OPEN` circuit breaker state
(`docs/architecture.md` Section 3, PDF A3.3) records that a gateway has
been *failing repeatedly* — it is an operational signal about recent
request outcomes, not a determination about any *specific* transaction's
payment status. These are different facts and must not be conflated:

- **An `OPEN` circuit breaker does NOT establish that a specific
  transaction's payment failed.** A transaction that was mid-flight
  *when* the breaker tripped may have already succeeded at the gateway
  before the failures that tripped the breaker even began.
- **The system must not skip verification solely because the circuit is
  OPEN.** The breaker's `OPEN` state governs whether *new* requests get
  routed to that gateway (per the router design) — it says nothing about
  whether an *already-sent* request's outcome can be safely ignored.
- **How an unknown outcome is preserved when the gateway genuinely cannot
  be queried safely:** if `check_status()` itself cannot be attempted
  (the breaker is `OPEN` specifically because even status-check requests
  are failing, not just payment requests), the transaction's outcome
  **remains Unknown** — it does **not** default to either success or
  failure. It is handed to the same background reconciliation path as
  Section 6's deadline-expiry case: the breaker's own documented
  `HALF-OPEN` recovery (`docs/architecture.md`, PDF A3.3) will eventually
  allow a test request through again, at which point a status check
  becomes attemptable; until then, the case sits as Unknown, logged for
  reconciliation, not auto-resolved.
- **No bypass or special recovery path is implemented here**, per your
  instruction — this section documents the *principle* (circuit state and
  payment outcome are separate facts) without building the mechanism that
  acts on it.

## 9. Idempotency retention: local vs. gateway-side [resolves prior open question 5]

**[PROPOSED POLICY]** These are two **separate, independently-managed**
concerns, and must not be designed as if they were one:

| | Local (`idempotency_keys.expires_at`) | Gateway-side |
|---|---|---|
| Who controls it | This project (already implemented, Phase 3 — `now() + 24 hours`, per `docs/database-schema.md`) | Each gateway, on its own schedule |
| What it governs | Whether *our own* `(merchant_id, key)` row is still around to detect a duplicate client request | Whether *the gateway* still recognizes a given idempotency key/request as a duplicate on its side |
| Verified facts available | The 24h figure is our own implemented default, not provider-sourced | Stripe's exact current retention window could not be confirmed to a single authoritative figure in this document's research — remains **[UNVERIFIED — NEEDS CONFIRMATION]**; Razorpay/PayU/UPI retention windows were not researched in this document at all and must not be assumed |

- **The critical rule, directly from your instruction:** an unresolved
  (Unknown-outcome) payment must **never** become eligible for a duplicate
  charge merely because our *local* `idempotency_keys` row expired. Local
  expiry is bookkeeping hygiene for *our* table, not a safety mechanism —
  Section 6 already establishes that an unresolved transaction is handed
  to reconciliation, not discarded, and nothing in this project's design
  should let a 24-hour timer silently override that. Concretely: a
  background reconciliation process (not yet designed) would need its own
  way of tracking "this transaction's outcome is still unknown" that does
  **not** depend on the local idempotency row still existing — otherwise,
  local expiry followed by a genuinely-new client retry with a *new*
  idempotency key could bypass the protection entirely, even though the
  underlying transaction's outcome was never actually resolved.
- **Why the two retention windows can't just be assumed to line up:** if
  our local key expires *before* the gateway would still recognize a
  retried request as a duplicate, a client retry after local expiry could
  reach the gateway with a technically "new" local key while the gateway
  itself still holds the original one — behavior in that case depends
  entirely on gateway-specific semantics not yet verified here.
- **Eventual cleanup/recovery policy: explicitly identified as pending
  design work, not decided in this document.** This includes: what
  actually resolves a transaction stuck in Unknown for longer than any
  gateway's own retention window, and whether/how expired-but-unresolved
  local rows get flagged rather than silently vanishing. Flagging this as
  a gap, not solving it here, per your instruction.

## 10. Remaining open questions

1. **Status-query exact numbers** (interval/attempts/deadline) — Section 6
   establishes the *policy shape* (configurable, never-a-proof-of-failure)
   but deliberately sets no values.
2. **PayU: v1 vs. v2 selection** — Section 3.1 now documents the verified
   differences; the choice itself is still pending, per your instruction.
3. **The reconciliation/background-verification process itself** — this
   document repeatedly hands unresolved outcomes to it, but it is not yet
   designed (PDF A5.5 describes intent; `reconciliation_log` table exists;
   no engine/process exists).
4. **Gateway-side idempotency retention windows for Razorpay, PayU, and
   UPI** — not researched in this document at all (only Stripe was
   partially researched and remains unconfirmed); needed before Section 9
   can move from "separate concerns, don't assume alignment" to specific
   guarantees.
5. **The stuck-local-row cleanup/recovery policy** flagged in Section 9 —
   explicitly unsolved.

No application code, schema, or migrations were touched to produce this
document or its updates. No real payment calls were made. No `fail()` was
called and no retry/failover/circuit-breaker-bypass logic was implemented,
per your instructions.

## 11. Implementation status (addendum)

Section 5.1's "clean decline, straightforward failover" example and
Section 4's decision table row ("Confirmed decline... Switch gateway?
Yes") were superseded by `docs/payment-outcome-design-proposal.md`
Section 2.0's later, stricter three-condition gate before any
implementation happened — being a Confirmed decline is necessary but not
sufficient; a decline reason must also be individually verified
`RetrySafety.SAFE_TO_RETRY`, and the provider's own retry policy must be
independently cleared (condition 3). That refined gate is what was
actually built in `app/api/payments.py` — see the design proposal's own
Section 7 addendum for exactly what's implemented, what remains
mock-only, and what is still unverified for every real provider
(including PayU, specifically excluded). This section's original
Section 5.1 example is left as written, as the historical record of the
early, later-revised framing — not edited in place, consistent with this
document's own "detailed record, not rewritten" role.
