"""Circuit breaker service -- PDF Section A3.3.

State storage: `gateway_health_metrics` is an append-only time series (new
rows are added, existing rows are never UPDATEd) -- the "current" circuit
state for a gateway is always its most recently recorded row, consistent
with the table's own name and the PDF's description of it as per-window
performance aggregates, not a single mutable current-state row.

Counter semantic (deliberately chosen, documented here once): each new row
represents "performance since the circuit was last fully healthy."
record_success() always writes failure_count=0 (a coherent response resets
the failure streak) and increments success_count from the previous row.
record_failure() always writes success_count=0 and increments
failure_count from the previous row -- so failure_count on the latest row
*is* exactly "consecutive failures since the last success," which is what
PDF Section A3.3's CLOSED-state description asks the breaker to track,
with no separate bookkeeping needed. This also gives the router a
recency-weighted signal (the current streak) rather than an unbounded
all-time total, which is a reasonable reading of the PDF's own "sliding
window" framing for scoring (Section A3.1) -- documented as a deliberate
simplification, not an oversight.

Thresholds (failure count / timeout seconds / half-open test count) come
from `gateway_config`, per the PDF's explicit requirement that circuit
breaker configuration be database-stored and changeable without
redeployment.

THE non-negotiable rule this service exists to protect (restated from
docs/payment-outcome-design-proposal.md Section 8): an OPEN circuit
breaker records that a gateway has been failing *operationally* -- it is
never evidence that any specific transaction's payment failed, and must
never be read that way by any other part of this project.
record_failure() must therefore only ever be called for an outcome where
the gateway did NOT give a clean, confirmed answer (pending, ambiguous,
unrecognized) -- never for a CONFIRMED_FAILURE (a clean decline), which
means the gateway is working perfectly; it just said no to this specific
payment. record_success() must be called for CONFIRMED_SUCCESS and
CONFIRMED_FAILURE alike, since both mean the gateway responded coherently.
Enforcing this mapping is the caller's (the router's) responsibility --
this service only implements the state machine itself.

Per-payment-method granularity (PDF A3.3: "may be healthy for card
payments but degraded for UPI"): every read/write method below takes an
optional `payment_method`. Writes (record_success/record_failure) go to
the (gateway, payment_method) bucket when a payment_method is given, or
the (gateway, NULL) "aggregate" bucket otherwise. Reads
(_latest_row/get_state/is_available) look up the specific
(gateway, payment_method) bucket first; if that bucket has never recorded
anything yet, they fall back to the aggregate bucket, so a payment method
that has no history of its own is judged by the gateway's overall health
rather than defaulting to "wide open with zero evidence" (which would let
a genuinely-failing gateway look perfectly healthy for every payment
method it hasn't been tried against yet). Once a method-specific bucket
has at least one row, it is authoritative for that method and the
aggregate bucket is no longer consulted for it -- this is what lets "card
healthy, UPI degraded" actually diverge once both have real traffic.
Circuit breaker THRESHOLDS (failure count / timeout / half-open test
count) remain per-gateway only (`gateway_config`, keyed by gateway alone)
-- the PDF doesn't ask for per-method configuration of those, only for the
STATE tracking to be able to diverge by method.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.gateway_config import GatewayConfig
from app.models.gateway_health_metrics import GatewayHealthMetric

CLOSED = "CLOSED"
OPEN = "OPEN"
HALF_OPEN = "HALF_OPEN"

_DEFAULT_FAILURE_THRESHOLD = 5
_DEFAULT_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class CircuitState:
    state: str
    consecutive_failures: int
    opened_at: datetime.datetime | None


def _as_utc(dt: datetime.datetime) -> datetime.datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=datetime.timezone.utc)


class CircuitBreakerService:
    def _row_for_bucket(
        self, session: Session, gateway: str, payment_method: str | None
    ) -> GatewayHealthMetric | None:
        # SQLAlchemy's .is_() lowers to Postgres "IS", which only accepts
        # NULL/TRUE/FALSE -- a non-None payment_method needs plain "=".
        method_filter = (
            GatewayHealthMetric.payment_method.is_(None)
            if payment_method is None
            else GatewayHealthMetric.payment_method == payment_method
        )
        return session.execute(
            select(GatewayHealthMetric)
            .where(GatewayHealthMetric.gateway == gateway, method_filter)
            .order_by(GatewayHealthMetric.recorded_at.desc(), GatewayHealthMetric.id.desc())
            .limit(1)
        ).scalar_one_or_none()

    def _latest_row(self, session: Session, gateway: str, payment_method: str | None = None) -> GatewayHealthMetric | None:
        """Per-(gateway, payment_method) lookup with fallback to the
        aggregate (payment_method=NULL) bucket -- see module docstring.
        """
        if payment_method is not None:
            specific = self._row_for_bucket(session, gateway, payment_method)
            if specific is not None:
                return specific
        return self._row_for_bucket(session, gateway, None)

    def _config(self, session: Session, gateway: str) -> GatewayConfig | None:
        return session.get(GatewayConfig, gateway)

    def _insert(
        self,
        session: Session,
        gateway: str,
        *,
        payment_method: str | None,
        success_count: int,
        failure_count: int,
        circuit_state: str,
        p95_latency_ms: int | None,
        commit: bool = True,
    ) -> GatewayHealthMetric:
        row = GatewayHealthMetric(
            gateway=gateway,
            payment_method=payment_method,
            window_start=datetime.datetime.now(datetime.timezone.utc),
            success_count=success_count,
            failure_count=failure_count,
            p95_latency_ms=p95_latency_ms,
            circuit_state=circuit_state,
        )
        session.add(row)
        if commit:
            session.commit()
        else:
            # Caller takes responsibility for committing (see
            # record_success/record_failure's `commit` parameter docstring)
            # -- still flushed, so this row and its generated id/recorded_at
            # are visible to the rest of the caller's same transaction.
            session.flush()
        return row

    def get_latest_metrics(
        self, session: Session, gateway: str, payment_method: str | None = None
    ) -> GatewayHealthMetric | None:
        """Public accessor for the raw latest row -- used by GatewayRouter
        to read success_count/failure_count/p95_latency_ms for scoring,
        without reaching into a private method.
        """
        return self._latest_row(session, gateway, payment_method)

    def get_state(self, session: Session, gateway: str, payment_method: str | None = None) -> CircuitState:
        row = self._latest_row(session, gateway, payment_method)
        if row is None:
            return CircuitState(CLOSED, 0, None)
        return CircuitState(
            row.circuit_state,
            row.failure_count,
            _as_utc(row.recorded_at) if row.circuit_state == OPEN else None,
        )

    def is_available(self, session: Session, gateway: str, payment_method: str | None = None) -> bool:
        """True if a new request may be routed to this gateway (optionally,
        for this specific payment method) right now.

        Handles the OPEN -> HALF_OPEN timeout transition as a side effect
        of checking (writes a new row), matching the PDF's description of
        this as an automatic, time-based transition rather than something
        a separate background job must drive. The new HALF_OPEN row is
        written to whichever bucket (specific or aggregate) was actually
        found OPEN, so the transition doesn't silently move a method's
        circuit into the aggregate bucket (or vice versa).
        """
        row = self._latest_row(session, gateway, payment_method)
        if row is None or row.circuit_state == CLOSED:
            return True
        if row.circuit_state == HALF_OPEN:
            # A test request is already outstanding -- PDF's own example
            # uses a single test request; don't let a second one race it.
            return False

        # OPEN: check whether the configured timeout has elapsed.
        config = self._config(session, gateway)
        timeout_seconds = config.circuit_breaker_timeout_seconds if config else _DEFAULT_TIMEOUT_SECONDS
        elapsed_seconds = (
            datetime.datetime.now(datetime.timezone.utc) - _as_utc(row.recorded_at)
        ).total_seconds()
        # Clamp negative elapsed to 0: Python's local clock and the DB
        # server's clock are two different clocks, and even on localhost
        # can disagree by a few ms (NTP drift, VM clock skew), which can
        # otherwise make a timeout_seconds=0 config (used by tests to
        # force an immediate transition) intermittently fail to elapse.
        if max(elapsed_seconds, 0.0) < timeout_seconds:
            return False

        self._insert(
            session, gateway, payment_method=row.payment_method,
            success_count=row.success_count, failure_count=row.failure_count,
            circuit_state=HALF_OPEN, p95_latency_ms=row.p95_latency_ms,
        )
        return True

    def record_success(
        self,
        session: Session,
        gateway: str,
        latency_ms: int | None = None,
        payment_method: str | None = None,
        *,
        commit: bool = True,
    ) -> CircuitState:
        """Call for CONFIRMED_SUCCESS or CONFIRMED_FAILURE outcomes only
        -- see module docstring. Always results in CLOSED: a coherent
        response (whether the payment itself was approved or declined)
        resets the failure streak, including resolving a HALF_OPEN test.
        Writes to the (gateway, payment_method) bucket if payment_method is
        given, else the aggregate bucket.

        `commit=False` (see docs/performance-diagnosis-p95.md): lets a
        caller batch this write into the SAME commit as other writes it's
        about to make in the same request (e.g. the final state transition
        and idempotency resolution) -- fewer separate fsyncs under load,
        with no change in what ends up durably persisted once the caller's
        own final commit happens. The caller is responsible for committing;
        this method still flushes, so the row is visible within the same
        session immediately.
        """
        previous = self._latest_row(session, gateway, payment_method)
        self._insert(
            session, gateway, payment_method=payment_method,
            success_count=(previous.success_count if previous else 0) + 1,
            failure_count=0,
            circuit_state=CLOSED,
            p95_latency_ms=latency_ms if latency_ms is not None else (previous.p95_latency_ms if previous else None),
            commit=commit,
        )
        return CircuitState(CLOSED, 0, None)

    def record_failure(
        self, session: Session, gateway: str, payment_method: str | None = None, *, commit: bool = True
    ) -> CircuitState:
        """Call ONLY for an outcome where the gateway did NOT give a
        clean, confirmed answer (pending/ambiguous/unrecognized) -- NEVER
        for a confirmed business decline. See module docstring. Writes to
        the (gateway, payment_method) bucket if payment_method is given,
        else the aggregate bucket. `commit` -- see record_success's
        docstring.
        """
        previous = self._latest_row(session, gateway, payment_method)
        config = self._config(session, gateway)
        threshold = config.circuit_breaker_failure_threshold if config else _DEFAULT_FAILURE_THRESHOLD

        if previous and previous.circuit_state == HALF_OPEN:
            # The test request failed -- re-open immediately, reset the
            # timeout clock (a fresh row's recorded_at starts the wait
            # over), per PDF A3.3: "Test request fails -> OPEN (reset timeout)".
            new_row = self._insert(
                session, gateway, payment_method=payment_method, success_count=0, failure_count=1,
                circuit_state=OPEN, p95_latency_ms=previous.p95_latency_ms, commit=commit,
            )
            return CircuitState(OPEN, 1, _as_utc(new_row.recorded_at))

        new_failures = (previous.failure_count if previous else 0) + 1
        next_state = OPEN if new_failures >= threshold else CLOSED
        new_row = self._insert(
            session, gateway, payment_method=payment_method, success_count=0, failure_count=new_failures,
            circuit_state=next_state, p95_latency_ms=previous.p95_latency_ms if previous else None, commit=commit,
        )
        return CircuitState(
            next_state, new_failures, _as_utc(new_row.recorded_at) if next_state == OPEN else None
        )
