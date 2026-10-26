# Provider Behavior Research — Razorpay, PayU, UPI

**Purpose:** research only, to inform future updates to
`docs/payment-outcome-handling.md` (not made yet — pending your review).
No application code, tests, schema, or migrations were touched. No real
payment calls were made.

**Date checked:** 2026-10-25.

**Labels used throughout**, exactly as requested:
- **Verified** — stated directly in the provider's own current official
  documentation, linked.
- **Not documented** — searched for specifically; no official page found
  addressing it. This is a real gap in the provider's public docs, not
  necessarily a gap in the provider's actual behavior — they may simply
  not publish it.
- **Needs confirmation** — official sources exist but disagree, are
  incomplete, or come from a secondary/community source standing in for
  an official one I could not locate.

---

## 1. Executive summary

- **Razorpay** has a documented idempotency mechanism, but it is
  **explicitly scoped to the Payout API only** (`X-Payout-Idempotency`
  header). No official documentation was found showing idempotency-key
  support for standard **payment/order creation** — the operation this
  project actually needs it for. This is a **Not documented** gap, not a
  confirmed absence, but it means Razorpay payment creation cannot
  currently be assumed to have gateway-side idempotency support.
- **PayU** has no documented "return the cached response on retry"
  idempotency mechanism at all. What it has instead is a **duplicate-txnid
  rejection guard**: reusing a `txnid` that already succeeded is rejected
  outright with a "duplicate Order ID" error — a fundamentally different
  (weaker, from an integration-safety standpoint) mechanism than true
  idempotency. Behavior for reusing a `txnid` after a *failed* attempt is
  **Not documented**.
- **UPI has no single provider-level API this project can integrate
  against directly.** NPCI does not publish a direct public merchant API;
  essentially all merchants (outside very large, specially-licensed
  players) integrate through a PSP/aggregator that already holds NPCI
  approvals. "UPI idempotency/retention" is therefore not a question with
  one answer — it depends entirely on which aggregator is chosen, which
  is itself an **open decision**, not yet made in this project.
- **A time-sensitive finding worth flagging prominently:** per Razorpay's
  own current documentation, **NPCI is deprecating the UPI Collect flow
  effective 28 February 2026** (with some exemptions), in favor of UPI
  Intent/QR. Given today's date, this is imminent or may have already
  taken effect. The original project PDF's A1.3 gateway table does not
  account for this, since it predates the change.
- The PayU v1-vs-v2 Verify Payment API comparison from the prior round
  holds up under deeper research; v2 is confirmed to be the one PayU's own
  docs describe as a *required* step of the normal payment flow (not only
  an error-recovery path), which is new, useful context for that pending
  decision (not a recommendation to choose it outright — see Section 6).
- **Second research pass resolved 2 of the 4 prior gaps, and
  substantially improved a 3rd:**
  - **Resolved:** Razorpay's behavior for a non-existent payment id is
    now Verified (`BAD_REQUEST_ERROR`, "The id provided does not exist" —
    but this same error also covers two unrelated causes, see Section 2.1).
  - **Resolved:** PayU's documented payment status vocabulary — found via
    PayU's own "Payment State Explanations" page, including the useful
    discovery that PayU has a named `dropped` status specifically for
    "gateway sent no response," directly matching this project's own
    "connection loss" category. See Section 3.1.
  - **Still not documented, confirmed again on a second, more targeted
    pass:** Razorpay's exact numeric rate limits. The dedicated
    "Pagination & Rate Limits" page was checked specifically and contains
    no number at all — this appears to be a genuine gap in Razorpay's
    public documentation, not a search-coverage miss.
  - **Still blocked on a prerequisite decision, not a research gap:**
    UPI rate limits/status codes — see Section 4.1 for exactly which
    downstream decisions this blocks.

---

## 2. Razorpay findings

### 2.1 Payment verification

- **Operation:** `GET /payments/:id` (Fetch Payment). Also
  `GET /orders/:id/payments` to list payments for an order. **[Verified]**
- **Required identifiers/auth:** standard Razorpay API key/secret basic
  auth (not separately re-verified in this round; consistent with prior
  research).
- **Status values documented for a standard payment:** `created`,
  `authorized`, `captured`, `refunded`, `failed`. **[Verified]**
  ([Razorpay: Payments entity](https://razorpay.com/docs/us/api/payments/entity.md))
- **"Pending":** **Not documented** for standard card/UPI payments. A
  `pending` status does appear, but only in the separate **BBPS Bill
  Payments API** (a different product), where it's one of
  `processing`/`pending`/`success`/`failed`. Do not assume ordinary
  payments can return `pending` — the documented enum for them does not
  include it.
- **"Not found" (fetching a non-existent payment id): now Verified**, via
  a second research pass. Razorpay's own Fetch Payment reference page
  documents the exact response: error code `BAD_REQUEST_ERROR`,
  description **"The id provided does not exist,"** tagged
  `source: business`, `step: payment_initiation`,
  `reason: input_validation_failed`. **[Verified]**
  ([Razorpay: Fetch Payment with ID](https://razorpay.com/docs/us/api/payments/fetch-with-id))
  Razorpay's general Common Errors page broadens this: the same
  "does not exist or access is unauthorised" message also covers two
  other causes — the entity belongs to a different account than the one
  making the request, or a test-mode id is used against live-mode
  credentials (or vice versa). **[Verified]** — so this project's future
  `check_status()` error handling should not assume a `BAD_REQUEST_ERROR`
  with this message *always* means "truly does not exist"; it could also
  mean a mode/account mismatch, which is a different kind of bug to
  surface than a genuinely missing payment.
  ([Razorpay: Common Errors](https://razorpay.com/docs/errors/common/))
  What this does **not** establish: whether this exact behavior is
  identical for every Razorpay entity type (orders, refunds) or only
  payments — the Common Errors page generalizes across entity types, but
  I did not independently verify the orders/refunds fetch endpoints
  return byte-identical error shapes.
- **Capture semantics:** attempting to capture a payment that is not
  currently `authorized` produces an error — i.e. the API itself enforces
  a one-way `authorized → captured` transition, which aligns with and
  reinforces this project's own state machine design. **[Verified]**
  ([Razorpay: Capture Payment](https://razorpay.com/docs/us/api/payments/capture.md))
- **Timeout/delayed-response behavior:** for payments (not payouts), if
  the issuing bank doesn't respond, Razorpay's Dashboard shows the
  payment as "Failed due to timeout" after a documented window — but
  Razorpay **continues polling the bank afterward**, and such a payment
  **can still later become authorized**. Razorpay explicitly recommends
  checking status before retrying a timed-out payment, specifically to
  avoid double-charging. **[Verified]**
  ([Razorpay: Late Payment Authorisations](https://razorpay.com/docs/payments/payments/late-authorisation/)
  — carried over from the prior research round, re-confirmed relevant
  here)
- **Rate limits / polling restrictions — second pass confirms still Not
  documented numerically.** Specifically checked Razorpay's dedicated
  **"Pagination & Rate Limits"** page (the page whose actual title and
  purpose is rate limits, not just a general API-conventions page) — it
  states a request Rate Limiter exists and limits requests within a time
  frame, instructs watching for HTTP `429` and implementing
  exponential/stepped backoff with randomization, but **contains no
  numeric figure** (no requests-per-second or -minute value) anywhere on
  the page. **[Verified that the page exists and is qualitative only;
  the actual numeric limit remains Not documented anywhere official]**
  ([Razorpay: Pagination & Rate Limits](https://razorpay.com/docs/api/pagination))
  Limit increases are available by contacting support, reviewed
  case-by-case, per the Common Errors page. **[Verified]**
  ([Razorpay: Common errors](https://razorpay.com/docs/errors/common))
  **What this does not establish:** whether the limit is per-API-key,
  per-account, or per-endpoint, or whether it differs between test and
  live mode — none of these are addressed on either page. Treat the
  numeric limit as account-specific and obtainable only from Razorpay
  support or the account dashboard, not from public documentation.

### 2.2 Idempotency

- **Payout API:** fully documented. Header `X-Payout-Idempotency`, key
  4–36 characters (letters/numbers/hyphens/underscores/spaces), Razorpay
  recommends a v4 UUID. A retry **must** send the identical request body;
  a different payload is rejected as `BAD_REQUEST`. Razorpay stores and
  returns the first response for repeated use of the same key. Mandatory
  for all payout requests since 15 March 2025. **[Verified]**
  ([Razorpay: Payout Idempotency](https://razorpay.com/docs/api/x/payout-idempotency.md),
  [Razorpay: Make a Request](https://razorpay.com/docs/api/x/payout-idempotency/make-request/))
- **Standard payment/order creation, and UPI collect specifically:** **Not
  documented.** No official page found describing an idempotency-key
  mechanism for these operations. Razorpay's own documented *recommended
  pattern* instead is to create one `order` per payment attempt and treat
  the `order_id` as the de-duplication anchor on the merchant's side —
  this is an integration pattern Razorpay recommends, not a
  provider-side idempotency guarantee. **This project must not assume
  Razorpay payment creation has the same "retry returns cached response"
  guarantee as its Payout API has.**
  ([Razorpay: UPI Collect — S2S v2](https://razorpay.com/docs/payments/payment-gateway/s2s-integration/json/v2/build-integration/upi/collect))
- **UPI collect polling requirement:** Razorpay's own docs state there is
  no redirect when a UPI collect payment completes — the integration
  **must poll** Razorpay's own API for the latest status. **[Verified]**
  ([Razorpay: UPI Collect — S2S v2](https://razorpay.com/docs/payments/payment-gateway/s2s-integration/json/v2/build-integration/upi/collect))
- **⚠️ UPI Collect deprecation:** per Razorpay's current documentation,
  **NPCI is deprecating the UPI Collect flow effective 28 February 2026**
  (iOS, mobile web, and some merchant categories exempted); Razorpay
  states most existing users must migrate to UPI Intent or UPI QR to
  continue accepting UPI payments. **[Verified, and time-sensitive given
  today's date]**
  ([Razorpay: UPI Collect — S2S v2](https://razorpay.com/docs/payments/payment-gateway/s2s-integration/json/v2/build-integration/upi/collect))

---

## 3. PayU: legacy (v1) vs. v2 Verify Payment API — expanded comparison

(Builds on the comparison already added to `docs/payment-outcome-handling.md`
Section 3.1 in the prior round; new findings from this round are marked.)

| Dimension | v1 (legacy) | v2 (JSON) |
|---|---|---|
| Availability / intended use | **[Verified]** PayU states v1 continues to be supported, with no disruption to existing integrations | **[Verified, new this round]** PayU's own v2 docs state you **must** call Verify Payment after creating a v2 payment, because the creation response typically shows `PENDING` — v2 treats this as a **required normal step**, not only an error-recovery path |
| Authentication | `hash = SHA-512(key\|command\|var1\|salt)` **[Verified]** | `Authorization: hmac username="...", algorithm="sha512", headers="date", signature="..."` + `Date` header; signature = `SHA-512(body\|date\|merchant_secret)` **[Verified]** |
| Identifier | `var1` = merchant's own `txnId` **[Verified]** | Body `txnId` = id returned by the v2/payments API **[Verified]** |
| Request/response format | Form-encoded request/response **[Verified]** | JSON request/response; fields include `mihpayId` (PayU's own transaction number) and `bankReferenceNumber` (successful transactions only) **[Verified]** |
| Documented status values | **Verified (new this round) — see detailed table below**, via PayU's own "Payment State Explanations" page | Same underlying status vocabulary appears to apply (v2's `PENDING` creation-response value matches the "Pending" bucket below), but this wasn't independently cross-checked against the v2 response schema specifically |
| Known pitfall (new this round) | — | A third-party PHP wrapper's example notes the **top-level `status` field in some PayU response contexts describes whether the API call itself executed, not the payment's outcome** — transaction-level status must be read from a different field. **[Needs confirmation]** against PayU's own schema docs directly before implementation, flagged here specifically because conflating these two fields would be a real, subtle bug. |
| Deprecation | **[Verified]** No deprecation notice found; "no immediate migration required" | No evidence found that v2 is mandatory yet |

### 3.1 PayU documented payment status values (new this round)

Found via PayU's own **"Payment State Explanations"** page — this is the
authoritative source this project's prior research round was missing.
**[Verified]**
([PayU: Payment State Explanations](https://docs.payu.in/reference/payment-state-explanations))

| Bucket | Status value | Documented meaning |
|---|---|---|
| Success | `auth` | Bank has authorized **and debited** the amount, but PayU has not yet captured it — notably, this will **not** show as `captured` on the dashboard even though the customer's money has moved. Directly relevant to this project's Section 2 "Confirmed success" category: the money moved at `auth`, before PayU's own capture step. |
| Success | `captured` | Transaction completed. |
| Failure | `userCancelled` | Customer explicitly cancelled. |
| Failure | `bounced` | Customer never clicked "Pay Now" on PayU's hosted page and abandoned it — PayU attributes this to either customer intent or connectivity issues, i.e. it does **not** distinguish those two causes in the status itself. |
| Failure | `dropped` | **PayU received no response from the downstream gateway/bank at all** — this is PayU's own documented name for exactly the "connection loss / no response" category this project's `docs/payment-outcome-handling.md` Section 2.4 describes, confirming that category is a real, named condition in at least one of this project's four providers. |
| Failure | `failed` | Gateway, issuer, or authentication failure. |
| Failure | `autoRefund` | PayU-initiated refund after PayU's **own reconciliation process** later discovers a transaction it had marked otherwise was actually successful — i.e. PayU's own system has an internal version of this project's reconciliation-engine concept. |
| Pending | `initiated` | Merchant has landed on PayU's page (earliest pending state). |
| Pending | `in progress` | Customer has clicked "Pay Now." |

**What this table does not establish:** PayU's page presents these as a
general "Payment State" vocabulary; I did **not** independently confirm
field-by-field that the `verify_payment` (v1) and v2 Verify Payment API
responses use this *exact* same enumerated set with no additions, nor
whether the page's visible rows are the complete set (the search results
used to compile this table were partial captures of the page; the full
page should be read directly before treating this as exhaustive).
**Recommend treating this as a strong, officially-sourced starting point,
not a guaranteed-complete enum**, until the live page is read in full or
confirmed against a sandbox response.

A separate but relevant finding: for Net Banking specifically, PayU's
docs state a `pending` transaction converts to `captured` or `failed`
"from the same day till T+2" — a concrete, documented example of exactly
the "Unknown outcome resolves later" pattern this project's Section 2.3
(Timeout) already assumes in principle. **[Verified]**
([PayU: Recurring Payment Transaction API](https://docs.payu.in/reference/recurring_payment_api))

**Recommendation on selection:** still **not made** — see Section 6.

---

## 4. UPI integration considerations

This section is different in kind from the Razorpay/PayU sections above,
because **"UPI" is not a single provider with its own public merchant
API** the way Razorpay and PayU are.

- **NPCI does not publish a direct public merchant-facing API.**
  [Needs confirmation — I did not find a current NPCI document that
  states this as an explicit policy, but every source checked, official
  and secondary, consistently describes merchant integration as going
  through a PSP/aggregator or acquiring bank, never directly against
  NPCI.] A 2017 NPCI circular (Circular 15B, "Single PSP Model — SDK
  Approach") describes a PSP-SDK-based integration pattern, which is the
  closest thing to an "official direct path" found — but it is 8 years
  old at the time of this research and may have been superseded.
  ([NPCI Circular 15B](https://www.npci.org.in/PDF/npci/upi/circular/2017/UPI%20Circular%2015B_single%20PSP%20Model_SDK%20approach%2015%20Sept.pdf))
- **Practical implication for this project:** "the relevant UPI
  integration option" is **itself an unresolved decision**, not a fact to
  research. The realistic choices are (a) UPI via Razorpay's own payment
  methods (since Razorpay is already one of this project's four
  gateways — this would mean UPI isn't really a 4th independent
  integration at all, just a payment method on an existing one), or
  (b) a separate dedicated UPI aggregator (Cashfree, Juspay, PhonePe
  Business, etc.), each with **its own distinct API, status codes, and
  idempotency behavior** that would need the same depth of research done
  here for Razorpay/PayU once chosen. This document does not pick one —
  that's a decision for you.
- **NPCI-level mechanisms that do apply regardless of aggregator choice:**
  the "deemed approved" outcome (an unresolved debit-reversal request
  gets treated as approved by rule after no timely response — from the
  2018 NPCI circular researched in the prior round) is an NPCI network
  behavior, not aggregator-specific, so it should hold true under any
  integration path chosen. [Verified at the NPCI-circular level, but the
  circular is 2018 and the "3 Check Transaction messages" figure that
  appeared in that circular's described back-end flow is **Needs
  confirmation** against anything more current.]
- **Example of how much this varies by aggregator (illustrative, not a
  recommendation):** Juspay (one possible aggregator, not currently used
  by this project) documents its own `responseCode`/`gatewayResponseCode`
  status scheme for UPI transaction status checks, including explicit
  `pending`, `not-found`, `expired`, and `dropout` codes. **This is
  Juspay's own scheme, not an NPCI-wide standard** — it is included here
  only to illustrate that aggregator-specific status vocabularies exist
  and differ; it must not be assumed to apply to whichever aggregator
  this project eventually selects.
  ([Juspay: Codes Guide](https://docs.juspay.io/upi-merchant-stack/docs/resources/codes-guide))

### 4.1 Decisions that depend on the eventual UPI integration choice (not resolved here)

Per your instruction, no aggregator is being chosen in this document —
this project doesn't yet have enough context (cost, existing Razorpay
relationship, volume, compliance appetite) for that to be a research
question rather than a business decision. Documented instead: exactly
*which* downstream decisions are blocked on it, so the dependency is
explicit rather than silently assumed away.

| Decision blocked on aggregator choice | Why it can't be resolved generically |
|---|---|
| The `check_status()` identifier UPI uses (Section 7 of `docs/payment-outcome-handling.md`) | Each aggregator keys status lookups differently (Juspay's example uses its own request id; Razorpay would use its own payment id if UPI is handled as a Razorpay payment method instead of a separate integration) |
| UPI-specific status vocabulary → this project's six-category mapping | Demonstrated above: Juspay's codes are Juspay-specific, not NPCI-wide; whatever aggregator is chosen will need its own mapping table, the same way Section 3.1 was just built for PayU |
| UPI rate limits / polling restrictions | Entirely aggregator-specific; NPCI itself doesn't expose a public rate-limit policy to research |
| UPI idempotency-key support for payment creation | Entirely aggregator-specific, same as Razorpay/PayU in Section 5 — cannot be answered without knowing which provider's docs to read |
| Collect vs. Intent vs. QR flow selection | Affected by the Section 2's documented 28 February 2026 Collect-flow deprecation regardless of aggregator, but *which* of Intent/QR to build is aggregator-dependent in how it's implemented |

**What must be checked once a provider is selected:** the same four-part
research this document just did for Razorpay and PayU — official
status-verification operation, documented status enum, idempotency
support (or its documented absence), and rate-limit guidance — repeated
against that specific aggregator's own official documentation. This
document is the template for that future research, not a substitute for
it.

---

## 5. Verification and idempotency comparison table

| | Razorpay | PayU | UPI |
|---|---|---|---|
| Status-check operation | `GET /payments/:id` **[Verified]** | Verify Payment API (v1 or v2) **[Verified]** | Depends entirely on chosen aggregator — **no single answer** |
| Required identifier | Razorpay payment id | Merchant `txnId` (v1) or v2 `txnId` | Aggregator-specific |
| Documented status values | `created`/`authorized`/`captured`/`refunded`/`failed` — **no `pending`** for standard payments **[Verified]** | `auth`/`captured` (success), `userCancelled`/`bounced`/`dropped`/`failed`/`autoRefund` (failure), `initiated`/`in progress` (pending) — **[Verified]**, see Section 3.1; not confirmed exhaustive | Varies by aggregator; **Not documented** at the NPCI level |
| "Not found" behavior | `BAD_REQUEST_ERROR`, "The id provided does not exist" **[Verified]** | Not researched this round | Not researched |
| Idempotency key for payment creation | **Not documented** (only Payout API has one) | **Not documented** (no true idempotency mechanism found — see duplicate-rejection note below) | Depends on aggregator — **not researched**, since no aggregator is chosen |
| What happens on same-key/same-id reuse | Payout API: returns cached first response **[Verified]**. Payment creation: **not documented**, so unknown. | txnid already succeeded → rejected with "duplicate Order ID" error. txnid used by a *failed* attempt → **Not documented**, genuinely unclear. | Unknown — aggregator-dependent |
| Different data under same key/id | Payout API: rejected as `BAD_REQUEST` **[Verified]**. Payment creation: untested/undocumented. | Not applicable in the same sense — PayU's mechanism isn't keyed on request-content hashing, it's a flat "has this id succeeded before" check | Unknown |
| Documented guarantee against duplicate charges on retry | **No** general guarantee found for payment creation; only the Payout API has one | **No** general guarantee found; only protects against reusing an id that *already succeeded*, which is a narrower guarantee than true idempotency | Unknown |
| Rate limits on status polling | Qualitative guidance only; no published numeric limit **[Needs confirmation]** | Not researched this round | Not researched (aggregator-dependent) |

**Do not assume duplicate-prevention-on-retry for payment creation at any
of the three** — this is the single most important takeaway from this
comparison, and it directly supports why `docs/payment-outcome-handling.md`'s
own application-level idempotency layer (already implemented, Phase 3) is
necessary rather than redundant: none of these providers' *payment
creation* endpoints appear to offer the same strength of guarantee their
other APIs (Razorpay Payouts) do.

---

## 6. Evidence-backed recommendations

Per your instruction, a recommendation is only made where the official
documentation provides enough evidence — otherwise the uncertainty is
stated plainly instead.

- **PayU v1 vs. v2: still no recommendation made.** The new evidence this
  round (v2 is a *required* step of PayU's own normal flow, not merely an
  error-recovery path) is relevant context but does not by itself settle
  which to build against — that depends on which overall PayU
  integration path (legacy form-based vs. v2 JSON) this project adopts
  for payment *creation* in the first place, which hasn't been decided
  and wasn't in scope for this research task.
- **Razorpay payment-creation idempotency: recommend treating it as
  absent** for design purposes, since no official documentation confirms
  it exists. This project's own application-level `IdempotencyService`
  (Phase 3) should **not** assume Razorpay provides a second layer of
  protection — it should be treated as the only guarantee in place until/
  unless Razorpay's own docs are found to say otherwise.
- **PayU payment-creation duplicate protection: recommend treating it as
  a weak, narrow safety net, not a substitute for this project's own
  idempotency layer.** It only blocks reuse of a txnid that already
  *succeeded* — it does not return a cached response, and its behavior
  after a failed/ambiguous attempt is undocumented.
- **UPI: no recommendation possible yet** — the prerequisite decision
  (which aggregator) hasn't been made, and nothing here should be read as
  implicitly recommending one.

---

## 7. Remaining unanswered questions — prioritized

Classification guide, per your instruction:
- **Blocking implementation:** the affected behavior (in
  `docs/payment-outcome-handling.md` or the future gateway adapters)
  cannot be correctly implemented without resolving this first — building
  ahead of it risks silently-wrong behavior, not just a missing nicety.
- **Configurable for now:** the behavior can be implemented with a
  value that lives in configuration (matching this project's existing
  pattern of `routing_config`/`gateway_config` as live-editable tables,
  not hard-coded constants) and revised later without a design change —
  getting the exact number wrong today doesn't silently corrupt anything,
  it's just suboptimal until corrected.
- **Deferred:** meaningless to resolve before a separate prerequisite
  (usually: an integration that doesn't exist yet) exists.

| # | Question | Classification | Reasoning |
|---|---|---|---|
| 1 | Does Razorpay's standard payment/order creation API support any idempotency mechanism? | **Blocking implementation** | This directly determines whether Razorpay's gateway adapter can rely on a second layer of duplicate-protection or must assume it has none. Guessing wrong here risks either over-trusting a protection that doesn't exist (a real double-charge risk) or redundant defensive code — but the *safe* default (assume absent, per Section 6) is already adopted, so this specifically blocks only *confirming* that default is correct, not blocking initial adapter construction itself. |
| 2 | PayU: does reusing a `txnid` from a *failed* attempt get rejected or accepted? | **Blocking implementation** | This is exactly the mechanism `docs/payment-outcome-handling.md` Section 9 depends on for the "confirmed failure is safe to retry" rule (2.2). If PayU silently rejects a retried `txnid` after a genuine failure, the orchestration layer's retry logic would need a *new* `txnid` per retry attempt — a concrete implementation detail, not a policy nuance — and building the PayU adapter's retry path without knowing this risks a broken retry flow, not just an unverified assumption. |
| 3 | PayU: is the Section 3.1 status table actually complete? | **Configurable for now** — with a caveat. Downgraded from "blocking" because the table already covers all three buckets (success/failure/pending) with specific, usable values; an adapter can be built against it today using an explicit "unrecognized status → treat as 2.6 Ambiguous" fallback (safe by construction, per this document's own core principle). Re-verify against the live page or a sandbox response before removing that fallback. |
| 4 | Which UPI integration path will this project use? | **Deferred** | Explicitly a business/architecture decision outside this research task's scope (Section 4.1) — nothing about it can be "resolved" by more research; it's a prerequisite decision, not an unknown fact. |
| 5 | Razorpay's exact numeric rate limits | **Configurable for now** | A polling/request-rate budget can be set conservatively in configuration (e.g. start low, raise it only after confirming via Razorpay support or observed `429` headroom) without blocking any other design decision. Already aligns with Section 6 of `docs/payment-outcome-handling.md`'s "configurable, not hard-coded" status-query policy. |
| 6 | PayU/UPI rate limits | **Deferred** (UPI) / **Configurable for now** (PayU, same reasoning as #5) | UPI is blocked on #4; PayU has the same safe path as Razorpay's rate limits. |
| 7 | Whether PayU's "duplicate Order ID" error and Razorpay's payout `BAD_REQUEST` carry machine-readable error codes suitable for the adapter interface | **Blocking implementation** | The `check_status()`/error-handling design in `docs/payment-outcome-handling.md` Section 7 needs to programmatically distinguish error types, not just display human-readable messages — building the adapter's error-mapping logic without this risks brittle string-matching against prose error descriptions, which is itself a real bug. |
| 8 | Whether the Razorpay "entity does not exist" error is identical across payments/orders/refunds | **Configurable for now** → effectively low-risk to proceed: this project currently only needs payment-status lookups; revisit if/when order- or refund-status lookups are built. |

**Net effect of this classification:** of the original 4 top-level gaps,
2 are now resolved (Razorpay not-found behavior, PayU status enum); of
what remains open, only 3 items (#1, #2, #7) are genuinely
**blocking** — and all three are PayU/Razorpay-specific facts, not UPI or
rate-limit questions, which can safely proceed on configuration defaults
or remain deferred.

---

## 8. Sources consulted (all dates checked: 2026-10-25)

- [Razorpay: Payments entity](https://razorpay.com/docs/us/api/payments/entity.md)
- [Razorpay: Capture Payment](https://razorpay.com/docs/us/api/payments/capture.md)
- [Razorpay: Fetch Payments for an Order](https://razorpay.com/docs/api/payments/fetch-payments-orders.md)
- [Razorpay: Fetch Payment with ID](https://razorpay.com/docs/us/api/payments/fetch-with-id) — **new this round**
- [Razorpay: Late Payment Authorisations](https://razorpay.com/docs/payments/payments/late-authorisation/)
- [Razorpay: Understand Razorpay APIs](https://razorpay.com/docs/api/understand)
- [Razorpay: Pagination & Rate Limits](https://razorpay.com/docs/api/pagination) — **new this round, the dedicated rate-limit page**
- [Razorpay: Common errors](https://razorpay.com/docs/errors/common)
- [Razorpay: Payout Idempotency](https://razorpay.com/docs/api/x/payout-idempotency.md)
- [Razorpay: Payout Idempotency — Make a Request](https://razorpay.com/docs/api/x/payout-idempotency/make-request/)
- [Razorpay: UPI Collect — S2S Integration v2](https://razorpay.com/docs/payments/payment-gateway/s2s-integration/json/v2/build-integration/upi/collect)
- [PayU: v1 Verify Payment API](https://docs.payu.in/docs/verify_payment_api)
- [PayU: v2 Verify Payment API](https://docs.payu.in/v2/reference/v2_verify_payment_api)
- [PayU: v2 Authentication Header](https://docs.payu.in/v2/reference/v2_authentication_with_payu_apis)
- [PayU: Check Payment API](https://docs.payu.in/reference/check_payment_api)
- [PayU: Error Handling](https://docs.payu.in/docs/error-handling)
- [PayU: Request parameters for _payment API](https://docs.payu.in/docs/addl_info-payment-apis)
- [PayU: Payment State Explanations](https://docs.payu.in/reference/payment-state-explanations) — **new this round, the key source resolving the status-enum gap**
- [PayU: Recurring Payment Transaction API](https://docs.payu.in/reference/recurring_payment_api) — **new this round**
- [NPCI: UPI OC 45 — Solutions to reduce deemed approved transactions (2018)](https://www.npci.org.in/PDF/npci/upi/circular/2018/UPI%20OC%2045%20-%20Solutions%20to%20reduce%20deemed%20approved%20transaction.pdf)
- [NPCI: UPI Circular 15B — Single PSP Model, SDK Approach (2017)](https://www.npci.org.in/PDF/npci/upi/circular/2017/UPI%20Circular%2015B_single%20PSP%20Model_SDK%20approach%2015%20Sept.pdf)
- [Juspay: Codes Guide](https://docs.juspay.io/upi-merchant-stack/docs/resources/codes-guide) (cited only to illustrate aggregator-specific variation, not as a provider this project uses)

**Secondary/community sources consulted for context, explicitly not
treated as official guarantees:** a PHP PayU wrapper's response-field
notes; a HikaShop support forum thread reporting PayU support's reply to
a merchant; a DrDroid third-party troubleshooting page on Razorpay error
codes (both the rate-limit and the "INVALID_PAYMENT_ID" pages); a
Rollout.com integration guide. None of these were used as the basis for
any **[Verified]** label in this document.
