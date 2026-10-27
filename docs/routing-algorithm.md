# Routing Algorithm Specification

PDF Section A3 ("Intelligent Gateway Routing Algorithm"), Day 14 deliverable.
Implementation: [`app/services/router.py`](../app/services/router.py)
(scoring), [`app/services/circuit_breaker.py`](../app/services/circuit_breaker.py)
(gateway health / availability).

## 1. Scoring formula

For each **available** gateway (see Section 2 for what "available" excludes),
a composite score is computed exactly as specified in PDF Section A3.2:

```
Score(gateway) =
    W_success * NormalizedSuccessRate(gateway)
  + W_latency * (1 - NormalizedLatency(gateway))
  + W_cost    * (1 - NormalizedCost(gateway))
  + W_health  * HealthScore(gateway)
  + W_fit     * FitScore(gateway, payment_method)
```

| Component | Formula | Source |
|---|---|---|
| `NormalizedSuccessRate` | `success_count / (success_count + failure_count)` of the gateway's latest `gateway_health_metrics` row (see Section 3) | `gateway_health_metrics` |
| `NormalizedLatency` | `(p95_latency_ms - min) / (max - min)` across the gateways actually being scored THIS call | `gateway_health_metrics.p95_latency_ms` |
| `NormalizedCost` | `(cost_percent - min) / (max - min)` across the gateways being scored | `gateway_config.cost_percent` |
| `HealthScore` | `1.0` CLOSED / `0.5` HALF_OPEN (`0.0` DOWN is never observed on a scored candidate — OPEN gateways are excluded before scoring, see Section 2) | circuit breaker state |
| `FitScore` | `1.0` if `gateway_config.supported_payment_methods` includes the requested `payment_method` (or none was given), else `0.0` | `gateway_config` |

Weights (`W_success`, `W_latency`, `W_cost`, `W_health`, `W_fit`) come from the
`routing_config` table (`config_key='default'`), **not hardcoded**, per PDF
A3.1 — readable/writable via `GET`/`PUT /api/v1/routing/config`
([`app/api/routing.py`](../app/api/routing.py)). PDF defaults: 0.35 / 0.20 /
0.20 / 0.15 / 0.10 (the table's own `CHECK` constraint enforces the five
weights always sum to exactly 1.000, using `NUMERIC` arithmetic — no
floating-point rounding risk).

A gateway with zero recorded calls in `NormalizedSuccessRate` defaults to a
neutral `1.0` (no evidence against it), not `0.0` — a never-used gateway
isn't unfairly bottom-ranked purely for being new.

The winner is the highest-scoring candidate; ties break on score descending,
then gateway name ascending (deterministic, since the PDF doesn't specify a
tie-break rule).

## 2. Availability gating (before scoring)

A gateway is excluded from the candidate set **entirely**, not merely
down-scored, if:
- its `gateway_config.enabled` is `false`, or
- it doesn't support the requested `payment_method`, or
- its circuit breaker is **OPEN** (PDF A3.3: "No requests routed to this
  gateway" while OPEN).

If the candidate set is empty after this filter, `NoAvailableGatewayError` is
raised — no gateway call is ever attempted, and the caller
([`app/api/payments.py`](../app/api/payments.py)) treats this as a case it's
certain no charge occurred, resolving the idempotency key as safe-to-retry.

## 3. Circuit breaker: per-gateway AND per-payment-method (PDF A3.3)

PDF A3.3's own example — "a gateway may be healthy for card payments but
degraded for UPI" — is implemented via a **fallback-to-aggregate** read
model, not a hard requirement that every payment method accumulate its own
history before it can be scored sensibly:

- **Writes** (`record_success`/`record_failure`) go to the
  `(gateway, payment_method)` bucket when a `payment_method` was given to the
  call, or the `(gateway, NULL)` "aggregate" bucket otherwise.
- **Reads** (`get_state`/`is_available`/`get_latest_metrics`) look up the
  specific `(gateway, payment_method)` bucket first; if that bucket has
  never recorded anything, they fall back to the aggregate bucket. Once a
  method-specific bucket has at least one row, it becomes authoritative for
  that method and the aggregate bucket is no longer consulted for it.

This means a payment method with no history of its own is judged by the
gateway's overall health (not treated as "zero evidence, wide open"), while
a payment method that *has* diverged from the gateway's overall health
(enough real traffic of its own) is scored on its own real numbers.

Circuit breaker **thresholds** (failure count / timeout seconds / half-open
test count) remain per-gateway only, from `gateway_config` — the PDF asks
for per-method *state* granularity, not per-method *configuration*.

## 4. HALF_OPEN tie-break rule (PDF A3.2, literal text)

> "If the selected gateway is in a degraded state (circuit breaker
> half-open), the second-highest scoring gateway is preferred unless the
> score difference is greater than 20%."

Applied in `GatewayRouter.select()` immediately after the score-descending
sort: if the top-ranked gateway's circuit is **HALF_OPEN** and a runner-up
exists, the runner-up is selected instead — **unless**
`(winner.score - runner_up.score) / winner.score > 0.20`, in which case the
original (degraded, but clearly best) winner is kept rather than routing to
something far worse. A HALF_OPEN gateway with no alternative candidate is
still selected (HALF_OPEN's "single test request allowed through" semantics,
not OPEN's full exclusion).

Test coverage:
[`tests/test_router.py`](../tests/test_router.py) — both branches
(override applied / override skipped past the 20% threshold) and the
no-runner-up edge case, with hand-derived expected scores.

## 5. Worked example (seeded data, `payment_method="card"`)

From the PDF A3.4 historical dataset seeded into `gateway_health_metrics`
(migration `9691e54675a2`), with default weights and all gateways CLOSED,
`payment_method="card"` excludes UPI entirely (card not in its
`supported_payment_methods`) and ranks the remaining three:

```
razorpay: score ≈ 0.8164   (best balance: strong success rate, lower cost
                             than Stripe, acceptable latency)
stripe:   score ≈ 0.7933   (best raw success rate and latency, but loses
                             on cost)
payu:     score ≈ 0.7700   (cheapest fixed fee, but worst latency)
```

Razorpay wins despite Stripe having the best success rate AND latency
individually — proof this is a genuine multi-criteria balance, not a
single-factor ranking. See
[`tests/test_router.py::test_card_payment_excludes_upi_and_selects_razorpay_on_balance`](../tests/test_router.py)
for the executable version of this example.

## 6. Known limitations

- Circuit breaker **thresholds** aren't configurable per payment method
  (only per gateway) — see Section 3.
- Rate limiting (PDF A8.4) and the dead-letter-queue pattern (A8.3) are not
  implemented; neither interacts with routing directly but both are
  documented gaps in the project's final report.
