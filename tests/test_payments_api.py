"""Tests for POST /api/v1/payments (app/api/payments.py).

Uses the `client` fixture from tests/conftest.py, which runs every request
inside the test's own rollback-per-test savepoint (via a FastAPI
dependency_overrides on get_db) -- so these tests exercise the real route,
real IdempotencyService, real TransactionStateMachine, and real mock
adapters together, against the real database, while leaving zero residue.
"""

import uuid

import pytest
from sqlalchemy import select

from app.models.idempotency_key import IdempotencyKey
from app.models.transaction import Transaction
from app.models.transaction_state_log import TransactionStateLog


def payload(merchant, **overrides):
    body = {
        "merchant_id": str(merchant.id),
        "merchant_order_id": "order-" + uuid.uuid4().hex,
        "amount_paise": 10000,
        "currency": "INR",
        "gateway": "razorpay",
    }
    body.update(overrides)
    return body


def payload_auto_routed(merchant, **overrides):
    """Same as payload(), but with no `gateway` key at all -- exercises
    the Phase 4 auto-routing path instead of explicit selection.
    """
    body = payload(merchant, **overrides)
    body.pop("gateway", None)
    return body


def headers(idempotency_key=None, mock_response=None, mock_delay_ms=None, mock_gateway_down=None):
    h = {"Idempotency-Key": idempotency_key or ("idem-" + uuid.uuid4().hex)}
    if mock_response is not None:
        h["X-Mock-Response"] = mock_response
    if mock_delay_ms is not None:
        h["X-Mock-Delay-Ms"] = str(mock_delay_ms)
    if mock_gateway_down is not None:
        h["X-Mock-Gateway-Down"] = str(mock_gateway_down).lower()
    return h


# ---------------------------------------------------------------------------
# 1. Success
# ---------------------------------------------------------------------------


def test_successful_payment_returns_201_authorised(client, db_session, merchant):
    key = "idem-" + uuid.uuid4().hex
    resp = client.post("/api/v1/payments", json=payload(merchant), headers=headers(key, "success"))

    assert resp.status_code == 201
    body = resp.json()
    assert body["state"] == "AUTHORISED"
    assert body["outcome_category"] == "confirmed_success"
    assert body["gateway_reference"] is not None
    assert body["gateway"] == "razorpay"

    txn = db_session.get(Transaction, uuid.UUID(body["id"]))
    assert txn.state == "AUTHORISED"

    idem_row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": key})
    assert idem_row.status == "COMPLETED"
    assert idem_row.response_code == 201


def test_default_mock_behaves_as_success(client, merchant):
    # No X-Mock-Response header at all -- must behave like a normal payment.
    resp = client.post("/api/v1/payments", json=payload(merchant), headers=headers())
    assert resp.status_code == 201
    assert resp.json()["outcome_category"] == "confirmed_success"


@pytest.mark.parametrize("gateway", ["razorpay", "stripe", "payu", "upi"])
def test_success_across_all_four_gateways(client, merchant, gateway):
    resp = client.post(
        "/api/v1/payments", json=payload(merchant, gateway=gateway), headers=headers(mock_response="success")
    )
    assert resp.status_code == 201
    assert resp.json()["gateway"] == gateway
    assert resp.json()["outcome_category"] == "confirmed_success"


# ---------------------------------------------------------------------------
# 2. Decline
# ---------------------------------------------------------------------------


def test_decline_returns_201_auth_failed_and_caches_as_completed(client, db_session, merchant):
    key = "idem-" + uuid.uuid4().hex
    resp = client.post("/api/v1/payments", json=payload(merchant), headers=headers(key, "decline"))

    assert resp.status_code == 201
    body = resp.json()
    assert body["state"] == "AUTH_FAILED"
    assert body["outcome_category"] == "confirmed_failure"

    idem_row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": key})
    # A clean decline is cached COMPLETED, not FAILED -- FAILED would mean
    # "safe to blindly reclaim this key for a new attempt," which is a
    # business decision for the future routing layer, not this endpoint.
    assert idem_row.status == "COMPLETED"


# ---------------------------------------------------------------------------
# 3. Ambiguous / pending outcomes -- the core safety behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mock_response", ["timeout", "server-error", "rate-limit"])
def test_ambiguous_outcomes_return_202_and_leave_everything_unresolved(
    client, db_session, merchant, mock_response
):
    key = "idem-" + uuid.uuid4().hex
    resp = client.post("/api/v1/payments", json=payload(merchant), headers=headers(key, mock_response))

    assert resp.status_code == 202
    body = resp.json()
    assert body["state"] == "AUTH_INITIATED"  # never moved past this
    assert body["outcome_category"] == "pending_or_processing"
    assert body["gateway_reference"] is None

    txn = db_session.get(Transaction, uuid.UUID(body["id"]))
    assert txn.state == "AUTH_INITIATED"

    idem_row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": key})
    assert idem_row.status == "PROCESSING"  # critically: NOT FAILED, NOT COMPLETED

    # Phase 3: the attempt is still traceable in the audit trail, even
    # though nothing transitioned.
    logs = db_session.execute(
        select(TransactionStateLog).where(TransactionStateLog.transaction_id == txn.id)
    ).scalars().all()
    non_transition_logs = [log for log in logs if log.event.startswith("GATEWAY_OUTCOME_")]
    assert len(non_transition_logs) == 1
    assert non_transition_logs[0].from_state == "AUTH_INITIATED"
    assert non_transition_logs[0].to_state == "AUTH_INITIATED"


def test_gateway_down_returns_202_pending(client, db_session, merchant):
    key = "idem-" + uuid.uuid4().hex
    resp = client.post(
        "/api/v1/payments", json=payload(merchant), headers=headers(key, mock_gateway_down=True)
    )
    assert resp.status_code == 202
    assert resp.json()["outcome_category"] == "pending_or_processing"
    idem_row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": key})
    assert idem_row.status == "PROCESSING"


def test_unrecognized_mock_response_returns_202_unrecognized(client, db_session, merchant):
    key = "idem-" + uuid.uuid4().hex
    resp = client.post(
        "/api/v1/payments", json=payload(merchant), headers=headers(key, "not-a-real-value")
    )
    assert resp.status_code == 202
    assert resp.json()["outcome_category"] == "unrecognized_provider_response"
    idem_row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": key})
    assert idem_row.status == "PROCESSING"


def test_retry_after_timeout_is_rejected_not_a_new_payment(client, db_session, merchant):
    """The core non-negotiable rule: a timeout must never authorize a
    second payment-creation attempt. Proven behaviorally, not just by
    reading the code: fire the same key twice after a simulated timeout
    and confirm only ONE transaction row ever exists for it.
    """
    key = "idem-" + uuid.uuid4().hex
    body = payload(merchant)

    first = client.post("/api/v1/payments", json=body, headers=headers(key, "timeout"))
    assert first.status_code == 202

    second = client.post("/api/v1/payments", json=body, headers=headers(key, "success"))
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "IDEMPOTENCY_KEY_IN_PROGRESS"

    # Exactly one transaction was ever created for this merchant_order_id.
    count = (
        db_session.query(Transaction)
        .filter(Transaction.merchant_id == merchant.id, Transaction.merchant_order_id == body["merchant_order_id"])
        .count()
    )
    assert count == 1


# ---------------------------------------------------------------------------
# 4. Idempotent replay
# ---------------------------------------------------------------------------


def test_identical_retry_after_success_returns_cached_response_not_a_new_payment(client, db_session, merchant):
    key = "idem-" + uuid.uuid4().hex
    body = payload(merchant)

    first = client.post("/api/v1/payments", json=body, headers=headers(key, "success"))
    assert first.status_code == 201

    second = client.post("/api/v1/payments", json=body, headers=headers(key, "success"))
    assert second.status_code == 201
    assert second.json() == first.json()  # byte-for-byte cached replay

    count = (
        db_session.query(Transaction)
        .filter(Transaction.merchant_id == merchant.id, Transaction.merchant_order_id == body["merchant_order_id"])
        .count()
    )
    assert count == 1


# ---------------------------------------------------------------------------
# 5. Conflicts
# ---------------------------------------------------------------------------


def test_same_key_different_payload_returns_409_conflict(client, merchant):
    key = "idem-" + uuid.uuid4().hex
    client.post("/api/v1/payments", json=payload(merchant), headers=headers(key, "success"))

    different = client.post(
        "/api/v1/payments", json=payload(merchant, amount_paise=99999), headers=headers(key, "success")
    )
    assert different.status_code == 409
    assert different.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def test_duplicate_merchant_order_id_under_different_key_returns_409(client, merchant):
    order_id = "order-" + uuid.uuid4().hex
    first = client.post(
        "/api/v1/payments",
        json=payload(merchant, merchant_order_id=order_id),
        headers=headers(mock_response="success"),
    )
    assert first.status_code == 201

    second = client.post(
        "/api/v1/payments",
        json=payload(merchant, merchant_order_id=order_id),
        headers=headers(mock_response="success"),  # different idempotency key
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "DUPLICATE_MERCHANT_ORDER_ID"


# ---------------------------------------------------------------------------
# 6. Validation
# ---------------------------------------------------------------------------


def test_missing_idempotency_key_header_is_422(client, merchant):
    resp = client.post("/api/v1/payments", json=payload(merchant))
    assert resp.status_code == 422


def test_invalid_gateway_is_422(client, merchant):
    resp = client.post(
        "/api/v1/payments", json=payload(merchant, gateway="not-a-real-gateway"), headers=headers()
    )
    assert resp.status_code == 422


def test_non_positive_amount_is_422(client, merchant):
    resp = client.post("/api/v1/payments", json=payload(merchant, amount_paise=0), headers=headers())
    assert resp.status_code == 422

    resp2 = client.post("/api/v1/payments", json=payload(merchant, amount_paise=-500), headers=headers())
    assert resp2.status_code == 422


# ---------------------------------------------------------------------------
# 7. Phase 4: auto-routing (no `gateway` field) and no-available-gateway
# ---------------------------------------------------------------------------


def test_omitting_gateway_auto_routes_to_upi(client, db_session, merchant):
    # No payment_method specified -> the router scores all four seeded
    # gateways unrestricted, and UPI wins decisively (see
    # tests/test_router.py for the independently-computed derivation).
    resp = client.post(
        "/api/v1/payments", json=payload_auto_routed(merchant), headers=headers(mock_response="success")
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["gateway"] == "upi"
    assert body["state"] == "AUTHORISED"

    from app.models.gateway_route import GatewayRoute

    routes = db_session.execute(
        select(GatewayRoute).where(GatewayRoute.transaction_id == uuid.UUID(body["id"]))
    ).scalars().all()
    assert len(routes) == 4  # all four candidates recorded, not just the winner
    assert sum(1 for r in routes if r.selected) == 1


def test_auto_routing_respects_payment_method_fit(client, merchant):
    resp = client.post(
        "/api/v1/payments",
        json=payload_auto_routed(merchant, payment_method="card"),
        headers=headers(mock_response="success"),
    )
    assert resp.status_code == 201
    # UPI doesn't support "card" -- razorpay wins among the other three
    # (see tests/test_router.py for the independently-computed derivation).
    assert resp.json()["gateway"] == "razorpay"


def test_no_available_gateway_returns_503_and_key_is_retryable(client, db_session, merchant):
    from app.models.gateway_config import GatewayConfig

    for name in ["razorpay", "stripe", "payu", "upi"]:
        db_session.get(GatewayConfig, name).enabled = False
    db_session.flush()

    key = "idem-" + uuid.uuid4().hex
    body = payload_auto_routed(merchant)  # same body reused for both calls -- same idempotency hash
    resp = client.post("/api/v1/payments", json=body, headers=headers(key, "success"))
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "NO_AVAILABLE_GATEWAY"

    # Unlike a timeout/ambiguous outcome, WE know for certain nothing was
    # attempted -- the key must be retryable (FAILED, reclaimable), not
    # stuck PROCESSING forever.
    idem_row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": key})
    assert idem_row.status == "FAILED"

    # Re-enable one gateway and confirm the SAME key can now succeed.
    db_session.get(GatewayConfig, "upi").enabled = True
    db_session.flush()
    retry = client.post("/api/v1/payments", json=body, headers=headers(key, "success"))
    assert retry.status_code == 201
    assert retry.json()["gateway"] == "upi"


def test_open_circuit_excludes_gateway_from_auto_routing(client, db_session, merchant):
    from app.services.circuit_breaker import CircuitBreakerService

    cb = CircuitBreakerService()
    for _ in range(5):  # default failure threshold
        cb.record_failure(db_session, "upi")

    resp = client.post(
        "/api/v1/payments",
        json=payload_auto_routed(merchant, payment_method="upi"),
        headers=headers(mock_response="success"),
    )
    # UPI is the only gateway supporting "upi" and its circuit is now OPEN.
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "NO_AVAILABLE_GATEWAY"


def test_ambiguous_outcome_does_not_open_the_circuit_from_a_single_timeout(client, db_session, merchant):
    # A single timeout must count as ONE additional operational failure
    # signal, never as evidence this specific payment failed, and must
    # not by itself trip a breaker whose threshold is 5. Checked against
    # the (upi, payment_method="upi") bucket specifically (Phase "per-
    # payment-method circuit breaker granularity," PDF A3.3): this request
    # passes payment_method="upi", so CircuitBreakerService.record_failure()
    # writes to that specific bucket, not the gateway-wide aggregate one --
    # see app/services/circuit_breaker.py's module docstring for the
    # fallback-to-aggregate read semantics this depends on. No row exists
    # yet for this SPECIFIC bucket, so this baseline read falls back to
    # the gateway-wide aggregate bucket (which carries UPI's seeded
    # baseline) -- still correctly reflects "the gateway's current
    # evidence" either way, which is all this test needs as its starting
    # point for the before/after delta below.
    from app.services.circuit_breaker import CircuitBreakerService

    baseline = CircuitBreakerService().get_state(db_session, "upi", "upi").consecutive_failures

    resp = client.post(
        "/api/v1/payments",
        json=payload_auto_routed(merchant, payment_method="upi"),
        headers=headers(mock_response="timeout"),
    )
    assert resp.status_code == 202

    from app.services.circuit_breaker import CLOSED

    state = CircuitBreakerService().get_state(db_session, "upi", "upi")
    assert state.state == CLOSED
    assert state.consecutive_failures == baseline + 1


def test_confirmed_decline_does_not_count_against_circuit_health(client, db_session, merchant):
    # A clean decline means the gateway answered perfectly correctly --
    # it must never count toward the circuit breaker's failure streak.
    # Checked against the (upi, payment_method="upi") bucket this request
    # actually writes to -- see the per-payment-method note above.
    client.post(
        "/api/v1/payments",
        json=payload_auto_routed(merchant, payment_method="upi"),
        headers=headers(mock_response="decline"),
    )

    from app.services.circuit_breaker import CLOSED, CircuitBreakerService

    state = CircuitBreakerService().get_state(db_session, "upi", "upi")
    assert state.state == CLOSED
    assert state.consecutive_failures == 0
