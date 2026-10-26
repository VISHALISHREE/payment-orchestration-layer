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
