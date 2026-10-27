"""Tests for app/services/circuit_breaker.py.

Uses the real `gateway_config`/`gateway_health_metrics` rows seeded by
migration 9691e54675a2 (razorpay/stripe/payu/upi, all CLOSED) -- these are
real, committed rows visible to every test via db_session's rollback
savepoint, same as any other pre-existing committed data. Any temporary
mutation a test makes to a seeded gateway_config row (e.g. a smaller
timeout, to test HALF_OPEN without a real 30s wait) is inside that test's
own savepoint and is rolled back afterward, same as every other
db_session-based test in this project -- the seed data is never
permanently altered.
"""

import datetime
import uuid

import pytest
from sqlalchemy import select

from app.models.gateway_config import GatewayConfig
from app.models.gateway_health_metrics import GatewayHealthMetric
from app.services.circuit_breaker import CLOSED, HALF_OPEN, OPEN, CircuitBreakerService

cb = CircuitBreakerService()


@pytest.fixture
def test_gateway(db_session) -> str:
    """A throwaway gateway name with no seeded history at all, so tests
    can exercise cold-start behavior without touching the real seeded
    razorpay/stripe/payu/upi rows. Not a real adapter name -- only used
    to key gateway_config/gateway_health_metrics rows for this test.
    """
    name = "test-gw-" + uuid.uuid4().hex[:8]
    db_session.add(
        GatewayConfig(
            gateway=name,
            display_name="Test Gateway",
            enabled=True,
            supported_payment_methods=["card"],
            cost_percent="0.0100",
            cost_fixed_paise=100,
            circuit_breaker_failure_threshold=3,
            circuit_breaker_timeout_seconds=30,
            circuit_breaker_half_open_test_count=1,
        )
    )
    db_session.flush()
    return name


# ---------------------------------------------------------------------------
# 1. Cold start
# ---------------------------------------------------------------------------


def test_fresh_gateway_with_no_history_is_closed_and_available(db_session, test_gateway):
    state = cb.get_state(db_session, test_gateway)
    assert state.state == CLOSED
    assert state.consecutive_failures == 0
    assert cb.is_available(db_session, test_gateway) is True


# ---------------------------------------------------------------------------
# 2. CLOSED -> stays CLOSED under threshold
# ---------------------------------------------------------------------------


def test_failures_below_threshold_stay_closed(db_session, test_gateway):
    # threshold = 3 for this fixture's gateway
    cb.record_failure(db_session, test_gateway)
    state = cb.record_failure(db_session, test_gateway)
    assert state.state == CLOSED
    assert state.consecutive_failures == 2
    assert cb.is_available(db_session, test_gateway) is True


def test_success_resets_the_failure_streak(db_session, test_gateway):
    cb.record_failure(db_session, test_gateway)
    cb.record_failure(db_session, test_gateway)
    state = cb.record_success(db_session, test_gateway)
    assert state.state == CLOSED
    assert state.consecutive_failures == 0

    # The streak genuinely restarts, not just capped -- two more failures
    # afterward must NOT trip the (threshold=3) breaker yet.
    state2 = cb.record_failure(db_session, test_gateway)
    state3 = cb.record_failure(db_session, test_gateway)
    assert state3.state == CLOSED
    assert state3.consecutive_failures == 2


# ---------------------------------------------------------------------------
# 3. CLOSED -> OPEN at threshold
# ---------------------------------------------------------------------------


def test_failures_at_threshold_open_the_circuit(db_session, test_gateway):
    cb.record_failure(db_session, test_gateway)
    cb.record_failure(db_session, test_gateway)
    state = cb.record_failure(db_session, test_gateway)  # 3rd -- hits threshold
    assert state.state == OPEN
    assert state.consecutive_failures == 3
    assert state.opened_at is not None


def test_open_circuit_is_not_available_before_timeout(db_session, test_gateway):
    for _ in range(3):
        cb.record_failure(db_session, test_gateway)
    assert cb.is_available(db_session, test_gateway) is False

    # Confirm no HALF_OPEN row was written just from checking.
    state = cb.get_state(db_session, test_gateway)
    assert state.state == OPEN


# ---------------------------------------------------------------------------
# 4. OPEN -> HALF_OPEN after timeout
# ---------------------------------------------------------------------------


def test_open_transitions_to_half_open_after_timeout_elapses(db_session, test_gateway):
    config = db_session.get(GatewayConfig, test_gateway)
    config.circuit_breaker_timeout_seconds = 0  # elapse immediately, for a fast test
    db_session.flush()

    for _ in range(3):
        cb.record_failure(db_session, test_gateway)
    assert cb.get_state(db_session, test_gateway).state == OPEN

    available = cb.is_available(db_session, test_gateway)
    assert available is True  # the one test request is let through
    assert cb.get_state(db_session, test_gateway).state == HALF_OPEN

    # A second check while still HALF_OPEN must NOT let another request
    # through -- PDF's own example uses a single test request.
    assert cb.is_available(db_session, test_gateway) is False


def test_open_stays_open_before_timeout_even_if_checked_repeatedly(db_session, test_gateway):
    config = db_session.get(GatewayConfig, test_gateway)
    config.circuit_breaker_timeout_seconds = 9999
    db_session.flush()

    for _ in range(3):
        cb.record_failure(db_session, test_gateway)

    assert cb.is_available(db_session, test_gateway) is False
    assert cb.is_available(db_session, test_gateway) is False
    assert cb.get_state(db_session, test_gateway).state == OPEN


# ---------------------------------------------------------------------------
# 5. HALF_OPEN resolution
# ---------------------------------------------------------------------------


def test_half_open_success_closes_the_circuit(db_session, test_gateway):
    config = db_session.get(GatewayConfig, test_gateway)
    config.circuit_breaker_timeout_seconds = 0
    db_session.flush()

    for _ in range(3):
        cb.record_failure(db_session, test_gateway)
    cb.is_available(db_session, test_gateway)  # transitions to HALF_OPEN
    assert cb.get_state(db_session, test_gateway).state == HALF_OPEN

    state = cb.record_success(db_session, test_gateway)
    assert state.state == CLOSED
    assert state.consecutive_failures == 0
    assert cb.is_available(db_session, test_gateway) is True


def test_half_open_failure_reopens_and_resets_the_timeout(db_session, test_gateway):
    config = db_session.get(GatewayConfig, test_gateway)
    config.circuit_breaker_timeout_seconds = 0
    db_session.flush()

    for _ in range(3):
        cb.record_failure(db_session, test_gateway)
    cb.is_available(db_session, test_gateway)  # -> HALF_OPEN
    before = datetime.datetime.now(datetime.timezone.utc)

    state = cb.record_failure(db_session, test_gateway)
    assert state.state == OPEN
    assert state.consecutive_failures == 1  # streak reset, not accumulated from before
    assert state.opened_at is not None
    assert state.opened_at >= before - datetime.timedelta(seconds=1)


# ---------------------------------------------------------------------------
# 6. Isolation between gateways and config fallback
# ---------------------------------------------------------------------------


def test_two_gateways_do_not_interfere(db_session, test_gateway):
    other = "test-gw-" + uuid.uuid4().hex[:8]
    db_session.add(
        GatewayConfig(
            gateway=other, enabled=True, supported_payment_methods=["card"],
            circuit_breaker_failure_threshold=3,
        )
    )
    db_session.flush()

    for _ in range(3):
        cb.record_failure(db_session, test_gateway)

    assert cb.get_state(db_session, test_gateway).state == OPEN
    assert cb.get_state(db_session, other).state == CLOSED
    assert cb.is_available(db_session, other) is True


def test_unconfigured_gateway_falls_back_to_default_thresholds(db_session):
    # No gateway_config row at all for this name -- record_failure() must
    # still work, using the module's documented defaults (5 / 30s).
    name = "totally-unconfigured-" + uuid.uuid4().hex[:8]
    for _ in range(4):
        state = cb.record_failure(db_session, name)
    assert state.state == CLOSED  # 4 < default threshold of 5
    state = cb.record_failure(db_session, name)
    assert state.state == OPEN  # 5th trips the default threshold


# ---------------------------------------------------------------------------
# 7. Real seeded gateways (razorpay/stripe/payu/upi) start CLOSED
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("gateway", ["razorpay", "stripe", "payu", "upi"])
def test_seeded_gateways_start_closed_and_available(db_session, gateway):
    assert cb.get_state(db_session, gateway).state == CLOSED
    assert cb.is_available(db_session, gateway) is True
    row = db_session.execute(
        select(GatewayHealthMetric).where(GatewayHealthMetric.gateway == gateway)
    ).scalars().all()
    assert len(row) >= 1  # the seed row exists


# ---------------------------------------------------------------------------
# 8. Per-payment-method granularity (PDF A3.3: "may be healthy for card
#    payments but degraded for UPI") -- see module docstring for the
#    fallback-to-aggregate semantics this depends on.
# ---------------------------------------------------------------------------


def test_failures_for_one_payment_method_do_not_affect_another(db_session, test_gateway):
    # Tip the "upi" bucket to OPEN; "card" must stay completely unaffected
    # -- a different bucket entirely, not merely a different score.
    for _ in range(3):
        cb.record_failure(db_session, test_gateway, payment_method="upi")
    assert cb.get_state(db_session, test_gateway, "upi").state == OPEN
    assert cb.get_state(db_session, test_gateway, "card").state == CLOSED
    assert cb.is_available(db_session, test_gateway, "card") is True
    assert cb.is_available(db_session, test_gateway, "upi") is False


def test_method_specific_bucket_falls_back_to_aggregate_when_empty(db_session, test_gateway):
    # Before ANY method-specific traffic, a method-specific read must fall
    # back to the gateway-wide aggregate bucket -- a brand-new payment
    # method shouldn't look like "zero evidence, wide open" when the
    # gateway itself already has a known-bad aggregate history.
    for _ in range(3):
        cb.record_failure(db_session, test_gateway)  # aggregate bucket (no payment_method)
    assert cb.get_state(db_session, test_gateway).state == OPEN

    # "netbanking" has never been recorded specifically -- falls back to
    # the aggregate's OPEN state rather than defaulting to CLOSED.
    assert cb.get_state(db_session, test_gateway, "netbanking").state == OPEN


def test_once_method_specific_bucket_exists_it_is_authoritative_not_the_aggregate(db_session, test_gateway):
    # Aggregate bucket is unhealthy...
    for _ in range(3):
        cb.record_failure(db_session, test_gateway)
    assert cb.get_state(db_session, test_gateway).state == OPEN

    # ...but "card" has its OWN healthy history recorded directly -- once
    # that bucket exists, it must be authoritative for "card", not
    # overridden by the (worse) aggregate bucket.
    cb.record_success(db_session, test_gateway, payment_method="card")
    assert cb.get_state(db_session, test_gateway, "card").state == CLOSED
    assert cb.is_available(db_session, test_gateway, "card") is True
