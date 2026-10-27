# ADR-002: Mock Gateway Simulation Approach

- **Status:** Accepted
- **Date:** Phase 1 (gateway adapter layer)
- **PDF reference:** Section B4.3 ("Mock Gateway Behaviour"), Day 5-6
  deliverable ("ADR-002 explaining gateway simulation approach")

## Context

The PDF requires four mock gateway adapters (Razorpay, Stripe, PayU, UPI)
that simulate realistic behavior and respond deterministically to a fixed
set of `X-Mock-*` control headers (`X-Mock-Response: success|timeout|
server-error|decline|rate-limit`, `X-Mock-Delay-Ms`, `X-Mock-Gateway-Down`),
so an automated test harness can trigger specific failure conditions on
demand (Section B4.2's "Phase 2: Scenario Testing").

## Decision

A single shared `PaymentGatewayAdapter` protocol
([`app/gateways/base.py`](../app/gateways/base.py)) with one shared
`_simulate()` helper implementing the `X-Mock-*` → outcome mapping ONCE,
and four thin per-gateway subclasses (`RazorpayMockAdapter`,
`StripeMockAdapter`, `PayUMockAdapter`, `UPIMockAdapter`) that each only
override what's genuinely gateway-specific (UPI's single-phase flow with no
`void()`, PayU's salted-SHA-512 webhook signature instead of HMAC,
Razorpay/Stripe's `HMAC-SHA256`).

## Rationale

- **Five-category outcome classification**
  (`CONFIRMED_SUCCESS` / `CONFIRMED_FAILURE` / `PENDING_OR_PROCESSING` /
  `AMBIGUOUS_OR_UNKNOWN` / `UNRECOGNIZED_PROVIDER_RESPONSE`), not a simple
  success/failure boolean — this is the single most important design
  decision in the whole project, and it comes directly from the mock
  layer. A `timeout` or `server-error` mock response is classified
  `PENDING_OR_PROCESSING`, never treated as proof of failure, which is
  what makes every downstream safety rule in this project possible
  (idempotency keys are never prematurely freed; the circuit breaker only
  ever records *operational* signal, never a specific payment's outcome —
  see `docs/payment-outcome-design-proposal.md`).
- **One shared `_simulate()` implementation** means the mapping from
  `X-Mock-Response` to outcome category is defined and tested exactly
  once, not reimplemented four times with four chances to drift out of
  sync. Per-gateway subclasses stay small and genuinely only express real
  gateway differences (so a reviewer can trust that any behavioral
  difference between two mock gateways is deliberate, not accidental).
- **`rate-limit` (HTTP 429) is treated conservatively as
  `AMBIGUOUS_OR_UNKNOWN`**, not `CONFIRMED_FAILURE` — a 429 means the
  REQUEST was rejected before the gateway necessarily attempted the
  charge, but this project has no way to verify that with certainty for
  every real-world gateway, so it's handled the same safe way as a
  timeout rather than assumed harmless.
- **Deterministic, header-driven control** (not randomized failure
  injection) because the PDF's automated test harness (Section B4.2) needs
  to trigger a SPECIFIC scenario on demand and assert a specific outcome —
  randomness would make the 15 FS-xx scenario tests flaky by construction.

## Alternatives considered

- **One independent class per gateway with no shared base logic:** more
  "realistic" in the sense that real gateway SDKs don't share code, but
  would have meant re-deriving and re-testing the
  outcome-category-from-mock-header mapping four times, with a much
  higher risk of one gateway silently classifying `timeout` differently
  from the others.
- **A single generic adapter parameterized by gateway name, with no
  subclasses at all:** rejected because genuine per-gateway differences
  (UPI's missing `void()`, PayU's different signature algorithm) would
  have needed scattered `if gateway == "upi":` branches inside otherwise
  shared logic — the subclass approach keeps those differences localized
  and explicit instead.

## Consequences

- Any new mock-controlled failure mode (if the PDF's header set were
  extended) is added once in `_simulate()` and is immediately available,
  correctly classified, to all four gateways without per-gateway changes.
- A genuinely gateway-specific behavior (e.g. UPI's `void_not_supported`)
  still requires a small, intentional override — which is the point: the
  base class can't silently hide a real behavioral difference.
