"""Tests for app/services/router.py.

Uses the real seeded gateway_config/gateway_health_metrics rows
(razorpay/stripe/payu/upi) from migration 9691e54675a2. The expected
winners below are not just "whatever the code returns" -- they are
computed independently from the PDF A3.2 formula and the seeded numbers
(see the module docstring's derivation in app/services/router.py and the
commit message for this test file), so these tests catch a wrong formula,
not just a code regression.
"""

import uuid

import pytest
from sqlalchemy import select

from app.models.gateway_config import GatewayConfig
from app.models.gateway_route import GatewayRoute
from app.services.circuit_breaker import CircuitBreakerService
from app.services.router import GatewayRouter, NoAvailableGatewayError

router = GatewayRouter()
cb = CircuitBreakerService()


@pytest.fixture
def txn_id(make_transaction) -> uuid.UUID:
    return make_transaction(state="CREATED").id


# ---------------------------------------------------------------------------
# 1. Unrestricted routing -- UPI should dominate (zero cost, best success
#    rate, lowest latency in the seeded data -- see router.py docstring)
# ---------------------------------------------------------------------------


def test_unrestricted_routing_selects_upi(db_session, txn_id):
    winner = router.select(db_session, txn_id, payment_method=None)
    assert winner.gateway == "upi"

    rows = db_session.execute(
        select(GatewayRoute).where(GatewayRoute.transaction_id == txn_id)
    ).scalars().all()
    assert len(rows) == 4  # all four candidates recorded
    selected = [r for r in rows if r.selected]
    assert len(selected) == 1
    assert selected[0].gateway == "upi"


# ---------------------------------------------------------------------------
# 2. Payment-method fit excludes UPI entirely for "card" -- and among the
#    remaining three, razorpay wins on the balanced multi-criteria formula
#    even though Stripe has the best raw success rate AND latency (Stripe
#    loses on cost; PayU loses on latency) -- proving this isn't a
#    single-factor ranking.
# ---------------------------------------------------------------------------


def test_card_payment_excludes_upi_and_selects_razorpay_on_balance(db_session, txn_id):
    winner = router.select(db_session, txn_id, payment_method="card")
    assert winner.gateway == "razorpay"

    rows = db_session.execute(
        select(GatewayRoute).where(GatewayRoute.transaction_id == txn_id)
    ).scalars().all()
    gateways_considered = {r.gateway for r in rows}
    assert gateways_considered == {"razorpay", "stripe", "payu"}  # upi never even considered

    by_gateway = {r.gateway: float(r.score) for r in rows}
    assert by_gateway["razorpay"] > by_gateway["stripe"] > by_gateway["payu"]


def test_upi_only_payment_method_selects_upi(db_session, txn_id):
    winner = router.select(db_session, txn_id, payment_method="upi")
    assert winner.gateway == "upi"
    rows = db_session.execute(
        select(GatewayRoute).where(GatewayRoute.transaction_id == txn_id)
    ).scalars().all()
    assert {r.gateway for r in rows} == {"upi"}  # the only gateway supporting "upi"


# ---------------------------------------------------------------------------
# 3. Open circuit excludes a gateway entirely, not just down-scores it
# ---------------------------------------------------------------------------


def test_open_circuit_breaker_excludes_gateway_from_candidates(db_session, txn_id):
    config = db_session.get(GatewayConfig, "razorpay")
    threshold = config.circuit_breaker_failure_threshold
    for _ in range(threshold):
        cb.record_failure(db_session, "razorpay")

    winner = router.select(db_session, txn_id, payment_method="card")
    assert winner.gateway == "stripe"  # next-best once razorpay is excluded

    rows = db_session.execute(
        select(GatewayRoute).where(GatewayRoute.transaction_id == txn_id)
    ).scalars().all()
    assert "razorpay" not in {r.gateway for r in rows}  # excluded, not just out-scored


# ---------------------------------------------------------------------------
# 4. Disabled / unsupported method -> no candidate at all
# ---------------------------------------------------------------------------


def test_disabled_gateways_are_never_candidates(db_session, txn_id):
    for name in ["razorpay", "stripe", "payu", "upi"]:
        db_session.get(GatewayConfig, name).enabled = False
    db_session.flush()

    with pytest.raises(NoAvailableGatewayError):
        router.select(db_session, txn_id, payment_method=None)


def test_unsupported_payment_method_raises_no_available_gateway(db_session, txn_id):
    with pytest.raises(NoAvailableGatewayError):
        router.select(db_session, txn_id, payment_method="carrier-pigeon")


# ---------------------------------------------------------------------------
# 5. gateway_routes bookkeeping
# ---------------------------------------------------------------------------


def test_at_most_one_selected_row_per_transaction_is_enforced(db_session, txn_id):
    router.select(db_session, txn_id, payment_method="card")
    # Attempting to mark a second row selected for the same transaction
    # must violate the table's own partial unique index.
    from sqlalchemy.exc import IntegrityError

    db_session.add(
        GatewayRoute(transaction_id=txn_id, gateway="payu", score=0.5, selected=True)
    )
    with pytest.raises(IntegrityError, match="ix_gateway_routes_one_selected_per_transaction"):
        db_session.flush()


# ---------------------------------------------------------------------------
# 6. PDF A3.2's HALF_OPEN tie-break rule: "If the selected gateway is in a
#    degraded state (circuit breaker half-open), the second-highest scoring
#    gateway is preferred unless the score difference is greater than 20%."
#
# Setup for both tests below: only razorpay and stripe are left as "card"
# candidates (payu disabled; upi doesn't support "card" at all -- see test
# #2 above). Latency and cost are set EQUAL between the two so those
# components contribute identically to both scores, isolating the test to
# just success_rate (0.35 weight) vs. the HALF_OPEN health penalty (0.15
# weight, 0.5 vs 1.0) -- the two factors whose interaction this rule is
# actually about. Health metric rows are inserted directly (not via
# record_success/record_failure) specifically so success_count/
# circuit_state can be set independently of each other -- this project's
# real record_failure() path always zeroes success_count on an OPEN/
# HALF_OPEN transition (see circuit_breaker.py), which would make it
# impossible to construct "HALF_OPEN but still has a strong historical
# success rate," a combination the PDF's rule is explicitly written to
# handle.
# ---------------------------------------------------------------------------


def _setup_two_candidate_half_open_scenario(db_session, *, razorpay_success_rate: float, stripe_success_rate: float):
    import datetime

    from app.models.gateway_health_metrics import GatewayHealthMetric
    from app.services.circuit_breaker import CLOSED, HALF_OPEN

    db_session.get(GatewayConfig, "payu").enabled = False
    rp_config = db_session.get(GatewayConfig, "razorpay")
    st_config = db_session.get(GatewayConfig, "stripe")
    st_config.cost_percent = rp_config.cost_percent  # tie cost between the two
    db_session.flush()

    now = datetime.datetime.now(datetime.timezone.utc)
    rp_success = round(razorpay_success_rate * 100)
    st_success = round(stripe_success_rate * 100)
    db_session.add_all([
        GatewayHealthMetric(
            gateway="razorpay", payment_method=None, window_start=now,
            success_count=rp_success, failure_count=100 - rp_success,
            p95_latency_ms=300, circuit_state=HALF_OPEN,
        ),
        GatewayHealthMetric(
            gateway="stripe", payment_method=None, window_start=now,
            success_count=st_success, failure_count=100 - st_success,
            p95_latency_ms=300, circuit_state=CLOSED,
        ),
    ])
    db_session.flush()


def test_half_open_winner_within_20pct_of_runner_up_is_overridden(db_session, txn_id, monkeypatch):
    # razorpay HALF_OPEN would naturally still win on raw score (100%
    # success vs. stripe's 70%, even after razorpay's own health penalty)
    # -- but the gap is only ~3.2%, well under the 20% threshold, so the
    # rule must switch the final pick to stripe.
    _setup_two_candidate_half_open_scenario(db_session, razorpay_success_rate=1.0, stripe_success_rate=0.70)
    # is_available() would otherwise treat an already-HALF_OPEN row as "a
    # test request already outstanding" and exclude it -- bypassed here so
    # this test can isolate the SCORER's tie-break rule itself, independent
    # of that separate single-test-request gating concern.
    monkeypatch.setattr(router._breaker, "is_available", lambda *a, **k: True)

    winner = router.select(db_session, txn_id, payment_method="card")
    assert winner.gateway == "stripe"


def test_half_open_winner_beyond_20pct_of_runner_up_is_kept(db_session, txn_id, monkeypatch):
    # Same setup, but stripe's success rate is pushed low enough that the
    # gap exceeds 20% -- the rule says stick with the original (degraded
    # but clearly best) winner rather than switch to a much worse gateway.
    _setup_two_candidate_half_open_scenario(db_session, razorpay_success_rate=1.0, stripe_success_rate=0.10)
    monkeypatch.setattr(router._breaker, "is_available", lambda *a, **k: True)

    winner = router.select(db_session, txn_id, payment_method="card")
    assert winner.gateway == "razorpay"


def test_half_open_gateway_as_sole_candidate_is_still_selected(db_session, txn_id, monkeypatch):
    # The tie-break rule only applies when a runner-up EXISTS. A HALF_OPEN
    # gateway with no alternative must still be selected (not raise
    # NoAvailableGatewayError) -- matching HALF_OPEN's "single test
    # request allowed through" semantics (PDF A3.3), not treated the same
    # as OPEN's full exclusion.
    import datetime

    from app.models.gateway_health_metrics import GatewayHealthMetric
    from app.services.circuit_breaker import HALF_OPEN

    for name in ("stripe", "payu"):
        db_session.get(GatewayConfig, name).enabled = False
    db_session.flush()

    db_session.add(
        GatewayHealthMetric(
            gateway="razorpay", payment_method=None,
            window_start=datetime.datetime.now(datetime.timezone.utc),
            success_count=50, failure_count=50, p95_latency_ms=300, circuit_state=HALF_OPEN,
        )
    )
    db_session.flush()
    monkeypatch.setattr(router._breaker, "is_available", lambda *a, **k: True)

    winner = router.select(db_session, txn_id, payment_method="card")
    assert winner.gateway == "razorpay"


# ---------------------------------------------------------------------------
# 7. `exclude` -- the mechanism cross-gateway failover (app/api/payments.py)
#    relies on to guarantee a gateway already tried this request can never
#    be re-selected.
# ---------------------------------------------------------------------------


def test_exclude_removes_the_named_gateway_even_though_it_would_otherwise_win(db_session, txn_id):
    # Unrestricted routing normally selects UPI (test #1 above) -- excluding
    # it must fall through to the next-best candidate, never raise, and
    # never record UPI in gateway_routes for THIS call.
    winner = router.select(db_session, txn_id, payment_method=None, exclude=frozenset({"upi"}))
    assert winner.gateway != "upi"

    rows = db_session.execute(
        select(GatewayRoute).where(GatewayRoute.transaction_id == txn_id)
    ).scalars().all()
    assert "upi" not in {r.gateway for r in rows}
    assert len(rows) == 3  # razorpay, stripe, payu -- upi excluded before scoring, not just out-ranked


def test_exclude_multiple_gateways_at_once(db_session, txn_id):
    winner = router.select(
        db_session, txn_id, payment_method=None, exclude=frozenset({"upi", "razorpay", "stripe"})
    )
    assert winner.gateway == "payu"  # the only remaining enabled candidate


def test_exclude_down_to_zero_candidates_raises_no_available_gateway(db_session, txn_id):
    with pytest.raises(NoAvailableGatewayError):
        router.select(
            db_session, txn_id, payment_method=None,
            exclude=frozenset({"razorpay", "stripe", "payu", "upi"}),
        )


def test_exclude_combines_with_existing_disabled_and_circuit_open_filtering(db_session, txn_id):
    # exclude is just one more pre-scoring filter -- disabled gateways and
    # open-circuit gateways are still removed exactly as before, on top of
    # whatever `exclude` removes.
    db_session.get(GatewayConfig, "payu").enabled = False
    db_session.flush()
    config = db_session.get(GatewayConfig, "stripe")
    for _ in range(config.circuit_breaker_failure_threshold):
        cb.record_failure(db_session, "stripe")

    # Candidates before exclude: razorpay, upi (stripe circuit-open, payu disabled).
    winner = router.select(db_session, txn_id, payment_method=None, exclude=frozenset({"upi"}))
    assert winner.gateway == "razorpay"

    rows = db_session.execute(
        select(GatewayRoute).where(GatewayRoute.transaction_id == txn_id)
    ).scalars().all()
    assert {r.gateway for r in rows} == {"razorpay"}
