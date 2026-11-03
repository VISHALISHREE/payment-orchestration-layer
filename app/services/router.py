"""Gateway routing engine -- PDF Section A3.

Scores every ENABLED gateway whose circuit breaker currently allows
traffic (CircuitBreakerService.is_available()) and which supports the
requested payment method, using the exact weighted formula from PDF
Section A3.2:

    Score = W_success * NormalizedSuccessRate
          + W_latency * (1 - NormalizedLatency)
          + W_cost    * (1 - NormalizedCost)
          + W_health  * HealthScore
          + W_fit     * FitScore

- NormalizedSuccessRate = success_count / (success_count + failure_count)
  from the gateway's latest gateway_health_metrics row (see
  app/services/circuit_breaker.py's docstring for what that row's counts
  represent -- performance since the circuit was last fully healthy).
  A gateway with zero recorded calls defaults to a neutral 1.0 (no
  evidence against it yet) rather than 0.0, so a never-used gateway isn't
  unfairly penalized to the bottom of the ranking.
- NormalizedLatency / NormalizedCost = min-max normalized across the
  gateways actually being scored THIS call (the PDF's own formula is
  relative to the observed min/max, not a fixed external scale).
- HealthScore = 1.0 (CLOSED) / 0.5 (HALF_OPEN) -- PDF A3.2. OPEN gateways
  are excluded from scoring entirely before this point (never routed to
  at all, per A3.3: "No requests routed to this gateway" while OPEN), so
  HealthScore == 0.0 never actually appears on a scored, available gateway.
- Circuit breaker state (and the success/latency history backing the
  score) is looked up per (gateway, payment_method) -- PDF A3.3's
  "implemented per-gateway and per-payment-method" requirement -- via
  CircuitBreakerService's fallback-to-aggregate lookup (see that module's
  docstring): a gateway/method pair with no history of its own is judged
  by the gateway's overall numbers, not treated as having zero evidence.
- HALF_OPEN tie-break (PDF A3.2, literal text): "If the selected gateway
  is in a degraded state (circuit breaker half-open), the second-highest
  scoring gateway is preferred unless the score difference is greater
  than 20%." Applied below AFTER the initial score-descending sort: if the
  top-ranked gateway is HALF_OPEN and a second candidate exists, the
  second is selected UNLESS (winner.score - second.score) / winner.score
  exceeds 0.20 -- i.e. normally prefer the non-degraded alternative, but
  not if doing so would cost more than a 20% drop in score.
- FitScore = 1.0 if the gateway's gateway_config.supported_payment_methods
  includes the requested payment_method (or no method was specified),
  else 0.0.

Weights come from `routing_config` (config_key='default'), per the PDF's
explicit "not hardcoded" requirement (Section A3.1).

Every gateway considered is recorded in `gateway_routes` with its full
score breakdown; the winner is marked selected=True -- the table's own
partial unique index enforces at most one winner per transaction.

Cross-gateway FAILOVER within a single request is orchestrated by the
caller (app/api/payments.py), not by this module -- this router still
only selects ONE gateway per call. What makes a bounded failover attempt
safe to build on top of this router is the `exclude` parameter on
`select()` below: a failover attempt passes the already-tried gateway(s)
there, guaranteeing the same gateway can never be re-selected, while
circuit-breaker filtering/HALF_OPEN handling/scoring all apply unchanged
to whatever candidates remain.

Per this project's own prior, carefully-reasoned conclusion
(docs/payment-outcome-design-proposal.md Sections 2.0-2.3), the caller
only invokes a second `select()` call for a CONFIRMED_FAILURE outcome
whose `RetrySafety` is explicitly `SAFE_TO_RETRY` AND whose provider has
no known, documented retry-safety gap (condition 3) -- see
app.gateways.base.FAILOVER_RETRY_POLICY_VERIFIED_GATEWAYS. No real
adapter's decline currently satisfies that gate (only a named, mock-only
test scenario does); this router has no awareness of that policy at all
-- it just scores whatever candidate set it's given.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.gateway_config import GatewayConfig
from app.models.gateway_route import GatewayRoute
from app.models.routing_config import RoutingConfig
from app.services.circuit_breaker import CLOSED, HALF_OPEN, CircuitBreakerService

_HEALTH_SCORE_BY_STATE = {CLOSED: 1.0, HALF_OPEN: 0.5}


class NoAvailableGatewayError(Exception):
    """No enabled, circuit-available, method-supporting gateway exists to
    route this payment to. A routing-layer failure to even select a
    gateway -- distinct from any payment outcome category, since no
    gateway call is ever attempted when this is raised.
    """

    def __init__(self, payment_method: str | None):
        self.payment_method = payment_method
        super().__init__(
            f"No available gateway for payment_method={payment_method!r} "
            "(all candidates are disabled, circuit-open, or don't support this method)."
        )


@dataclass(frozen=True)
class GatewayScore:
    gateway: str
    score: float
    success_rate_component: float
    latency_component: float
    cost_component: float
    health_component: float
    fit_component: float


class GatewayRouter:
    def __init__(self, circuit_breaker: CircuitBreakerService | None = None):
        self._breaker = circuit_breaker or CircuitBreakerService()

    def _weights(self, session: Session) -> RoutingConfig:
        config = session.get(RoutingConfig, "default")
        if config is None:
            raise RuntimeError(
                "No routing_config row found (expected config_key='default'). "
                "Run migrations (the seed migration creates it) before using the router."
            )
        return config

    def _candidates(
        self, session: Session, payment_method: str | None, exclude: frozenset[str] | None = None
    ) -> list[GatewayConfig]:
        all_configs = (
            session.execute(select(GatewayConfig).where(GatewayConfig.enabled.is_(True))).scalars().all()
        )
        if exclude:
            all_configs = [c for c in all_configs if c.gateway not in exclude]
        if payment_method is None:
            return list(all_configs)
        return [
            c
            for c in all_configs
            if c.supported_payment_methods is None or payment_method in c.supported_payment_methods
        ]

    @staticmethod
    def _normalize(value: float, lo: float, hi: float) -> float:
        if hi == lo:
            return 0.0
        return (value - lo) / (hi - lo)

    def select(
        self,
        session: Session,
        transaction_id: uuid.UUID,
        payment_method: str | None = None,
        *,
        exclude: frozenset[str] | None = None,
        persist_as_selected: bool = True,
    ) -> GatewayScore:
        """Scores all eligible gateways, records every candidate (and,
        normally, the winner) to gateway_routes, and returns the winning
        GatewayScore.

        `exclude` removes named gateways from candidacy entirely, BEFORE
        scoring -- same treatment as a disabled gateway (never scored,
        never written to gateway_routes for this call), not merely a
        down-rank. This is what lets a cross-gateway failover attempt
        (app/api/payments.py) guarantee it can never re-select a gateway
        that was already tried for this same payment: the previously-
        attempted gateway(s) are passed here, not checked after the fact.

        `persist_as_selected` (default True): whether the winning
        candidate's gateway_routes row is written with `selected=True`.
        MUST be False for any call after the first one made for a given
        transaction_id -- `gateway_routes` has a pre-existing, unchanged
        partial unique index (`ix_gateway_routes_one_selected_per_
        transaction`) enforcing AT MOST ONE selected=True row EVER per
        transaction, at the database level. This index was not designed
        with multiple routing events per transaction in mind and cannot
        be changed here (no schema/migration changes permitted for this
        feature) -- so a failover's second `select()` call still scores
        and records every candidate it considered (for the same
        transparency/debuggability as the first call), just never flips
        `selected=True` on any of them. The authoritative record of which
        gateway a failover attempt actually used is the corresponding
        ROUTE_SELECTED entry in `transaction_state_log` (its
        `event_metadata.selected_gateway`), not a second gateway_routes
        "selected" flag -- see app/api/payments.py.

        Raises NoAvailableGatewayError if no gateway is eligible at all
        (including when `exclude` is why the candidate set is empty --
        e.g. only one gateway was ever enabled/available, and it was
        already tried).
        """
        weights = self._weights(session)
        candidates = self._candidates(session, payment_method, exclude=exclude)

        # Circuit-open gateways are excluded entirely, not merely
        # down-scored -- PDF A3.3. Availability and metrics are both
        # looked up per (gateway, payment_method) -- A3.3's per-method
        # granularity requirement.
        available = [c for c in candidates if self._breaker.is_available(session, c.gateway, payment_method)]
        if not available:
            raise NoAvailableGatewayError(payment_method)

        rows = {c.gateway: self._breaker.get_latest_metrics(session, c.gateway, payment_method) for c in available}

        success_rates: dict[str, float] = {}
        latencies: dict[str, float] = {}
        costs: dict[str, float] = {}
        circuit_states: dict[str, str] = {}
        for c in available:
            row = rows[c.gateway]
            total = (row.success_count + row.failure_count) if row else 0
            success_rates[c.gateway] = (row.success_count / total) if total > 0 else 1.0
            latencies[c.gateway] = float(row.p95_latency_ms) if row and row.p95_latency_ms is not None else 0.0
            costs[c.gateway] = float(c.cost_percent or 0)
            circuit_states[c.gateway] = row.circuit_state if row else CLOSED

        min_latency, max_latency = min(latencies.values()), max(latencies.values())
        min_cost, max_cost = min(costs.values()), max(costs.values())

        scores: list[GatewayScore] = []
        for c in available:
            fit_score = 1.0
            if payment_method is not None and c.supported_payment_methods is not None:
                fit_score = 1.0 if payment_method in c.supported_payment_methods else 0.0
            health_score = _HEALTH_SCORE_BY_STATE.get(circuit_states[c.gateway], 0.0)

            success_component = float(weights.weight_success_rate) * success_rates[c.gateway]
            latency_component = float(weights.weight_latency) * (
                1 - self._normalize(latencies[c.gateway], min_latency, max_latency)
            )
            cost_component = float(weights.weight_cost) * (
                1 - self._normalize(costs[c.gateway], min_cost, max_cost)
            )
            health_component = float(weights.weight_health) * health_score
            fit_component = float(weights.weight_fit) * fit_score
            total_score = (
                success_component + latency_component + cost_component + health_component + fit_component
            )

            scores.append(
                GatewayScore(
                    gateway=c.gateway,
                    score=total_score,
                    success_rate_component=success_component,
                    latency_component=latency_component,
                    cost_component=cost_component,
                    health_component=health_component,
                    fit_component=fit_component,
                )
            )

        # Deterministic tie-break: score desc, then gateway name asc --
        # PDF doesn't specify a tie-break rule; alphabetical is simple,
        # stable, and testable, not an invented sophistication.
        scores.sort(key=lambda s: (-s.score, s.gateway))
        winner = scores[0]

        # PDF A3.2's HALF_OPEN degraded-gateway rule (see module docstring
        # for the exact quoted text): if the top-ranked gateway is
        # currently HALF_OPEN and there's a runner-up, prefer the runner-up
        # UNLESS doing so would cost more than a 20% score drop -- in which
        # case stick with the (degraded but clearly best) original winner.
        if circuit_states.get(winner.gateway) == HALF_OPEN and len(scores) > 1:
            runner_up = scores[1]
            score_drop = (winner.score - runner_up.score) / winner.score if winner.score != 0 else 0.0
            if score_drop <= 0.20:
                winner = runner_up

        for s in scores:
            session.add(
                GatewayRoute(
                    transaction_id=transaction_id,
                    gateway=s.gateway,
                    score=round(s.score, 4),
                    success_rate_component=round(s.success_rate_component, 4),
                    latency_component=round(s.latency_component, 4),
                    cost_component=round(s.cost_component, 4),
                    health_component=round(s.health_component, 4),
                    fit_component=round(s.fit_component, 4),
                    selected=(persist_as_selected and s.gateway == winner.gateway),
                )
            )
        session.commit()
        return winner
