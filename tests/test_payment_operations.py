"""Tests for app/api/payment_operations.py (capture/void/refund/GET/timeline).

Uses the same `client`/`merchant` fixtures as test_payments_api.py. Each
test first creates a real AUTHORISED (or further-advanced) transaction
through the actual payments API, rather than inserting rows directly, so
`txn.gateway`/`gateway_reference` are realistic and every operation goes
through the real adapter + state machine + idempotency stack end to end.
"""

import uuid

import pytest

from app.models.refund import Refund
from app.models.transaction import Transaction


def _create_authorised(client, merchant, amount_paise=10000, gateway="razorpay"):
    resp = client.post(
        "/api/v1/payments",
        json={
            "merchant_id": str(merchant.id),
            "merchant_order_id": "order-" + uuid.uuid4().hex,
            "amount_paise": amount_paise,
            "currency": "INR",
            "gateway": gateway,
        },
        headers={"Idempotency-Key": "idem-" + uuid.uuid4().hex, "X-Mock-Response": "success"},
    )
    assert resp.status_code == 201, resp.json()
    return resp.json()


def op_headers(idempotency_key=None, mock_response=None):
    h = {"Idempotency-Key": idempotency_key or ("idem-" + uuid.uuid4().hex)}
    if mock_response is not None:
        h["X-Mock-Response"] = mock_response
    return h


# ---------------------------------------------------------------------------
# GET /payments/{id}
# ---------------------------------------------------------------------------


def test_get_payment_returns_current_state(client, merchant):
    payment = _create_authorised(client, merchant)
    resp = client.get(f"/api/v1/payments/{payment['id']}")
    assert resp.status_code == 200
    assert resp.json()["state"] == "AUTHORISED"
    assert resp.json()["outcome_category"] is None  # no gateway call just happened


def test_get_nonexistent_payment_is_404(client, merchant):
    resp = client.get(f"/api/v1/payments/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "TRANSACTION_NOT_FOUND"


def test_get_timeline_lists_transitions_in_order(client, merchant):
    payment = _create_authorised(client, merchant)
    resp = client.get(f"/api/v1/payments/{payment['id']}/timeline")
    assert resp.status_code == 200
    events = [e["event"] for e in resp.json()]
    assert events == ["ROUTE_SELECTED", "AUTH_INITIATED", "AUTHORISED"]


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def test_full_capture_succeeds(client, merchant, db_session):
    payment = _create_authorised(client, merchant, amount_paise=10000)
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/capture", json={}, headers=op_headers(mock_response="success")
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["state"] == "CAPTURED"
    assert body["captured_amount_paise"] == 10000

    txn = db_session.get(Transaction, uuid.UUID(payment["id"]))
    assert txn.captured_amount_paise == 10000


def test_partial_then_remainder_capture(client, merchant):
    payment = _create_authorised(client, merchant, amount_paise=10000)

    partial = client.post(
        f"/api/v1/payments/{payment['id']}/capture",
        json={"amount_paise": 4000},
        headers=op_headers(mock_response="success"),
    )
    assert partial.status_code == 200
    assert partial.json()["state"] == "PARTIALLY_CAPTURED"
    assert partial.json()["captured_amount_paise"] == 4000

    remainder = client.post(
        f"/api/v1/payments/{payment['id']}/capture", json={}, headers=op_headers(mock_response="success")
    )
    assert remainder.status_code == 200
    assert remainder.json()["state"] == "CAPTURED"
    assert remainder.json()["captured_amount_paise"] == 10000


def test_capture_exceeding_remaining_amount_is_422(client, merchant):
    payment = _create_authorised(client, merchant, amount_paise=10000)
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/capture",
        json={"amount_paise": 15000},
        headers=op_headers(mock_response="success"),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "CAPTURE_AMOUNT_EXCEEDS_REMAINING"


def test_capture_on_wrong_state_is_409(client, merchant):
    payment = _create_authorised(client, merchant)
    client.post(
        f"/api/v1/payments/{payment['id']}/capture", json={}, headers=op_headers(mock_response="success")
    )  # now CAPTURED
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/capture", json={}, headers=op_headers(mock_response="success")
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "INVALID_OPERATION_FOR_STATE"


def test_capture_ambiguous_outcome_stays_at_capture_initiated(client, merchant, db_session):
    payment = _create_authorised(client, merchant)
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/capture", json={}, headers=op_headers(mock_response="timeout")
    )
    assert resp.status_code == 202
    assert resp.json()["state"] == "CAPTURE_INITIATED"

    txn = db_session.get(Transaction, uuid.UUID(payment["id"]))
    assert txn.state == "CAPTURE_INITIATED"
    assert txn.captured_amount_paise is None  # never speculatively updated


def test_capture_idempotent_replay(client, merchant):
    payment = _create_authorised(client, merchant)
    key = "idem-" + uuid.uuid4().hex
    first = client.post(
        f"/api/v1/payments/{payment['id']}/capture", json={}, headers=op_headers(key, "success")
    )
    second = client.post(
        f"/api/v1/payments/{payment['id']}/capture", json={}, headers=op_headers(key, "success")
    )
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


# ---------------------------------------------------------------------------
# Void
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("gateway", ["razorpay", "stripe", "payu"])
def test_void_succeeds_for_three_phase_gateways(client, merchant, gateway):
    payment = _create_authorised(client, merchant, gateway=gateway)
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/void", json={}, headers=op_headers(mock_response="success")
    )
    assert resp.status_code == 200
    assert resp.json()["state"] == "VOIDED"


def test_void_on_wrong_state_is_409(client, merchant):
    payment = _create_authorised(client, merchant)
    client.post(
        f"/api/v1/payments/{payment['id']}/capture", json={}, headers=op_headers(mock_response="success")
    )  # now CAPTURED, voiding no longer valid
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/void", json={}, headers=op_headers(mock_response="success")
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "INVALID_OPERATION_FOR_STATE"


def test_void_ambiguous_outcome_leaves_key_processing(client, merchant, db_session):
    from app.models.idempotency_key import IdempotencyKey

    payment = _create_authorised(client, merchant)
    key = "idem-" + uuid.uuid4().hex
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/void", json={}, headers=op_headers(key, "timeout")
    )
    assert resp.status_code == 202
    assert resp.json()["state"] == "VOID_INITIATED"

    idem_row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": key})
    assert idem_row.status == "PROCESSING"


def test_upi_void_is_always_a_confirmed_failure_not_fabricated_success(client, merchant):
    payment = _create_authorised(client, merchant, gateway="upi")
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/void", json={}, headers=op_headers(mock_response="success")
    )
    # Even with X-Mock-Response: success, UPI has no void capability --
    # must not fabricate a VOIDED state.
    assert resp.status_code == 200  # confirmed outcome, cached via complete()
    assert resp.json()["state"] == "VOID_INITIATED"  # never transitioned to VOIDED
    assert resp.json()["outcome_category"] == "confirmed_failure"


# ---------------------------------------------------------------------------
# Refund
# ---------------------------------------------------------------------------


def _capture_full(client, payment):
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/capture", json={}, headers=op_headers(mock_response="success")
    )
    assert resp.status_code == 200
    return resp.json()


def test_full_refund_succeeds(client, merchant, db_session):
    payment = _create_authorised(client, merchant, amount_paise=10000)
    _capture_full(client, payment)

    resp = client.post(
        f"/api/v1/payments/{payment['id']}/refund", json={}, headers=op_headers(mock_response="success")
    )
    assert resp.status_code == 201
    assert resp.json()["state"] == "REFUNDED"
    assert resp.json()["amount_paise"] == 10000

    txn = db_session.get(Transaction, uuid.UUID(payment["id"]))
    assert txn.state == "REFUNDED"

    refund_rows = db_session.query(Refund).filter(Refund.transaction_id == txn.id).all()
    assert len(refund_rows) == 1
    assert refund_rows[0].state == "REFUNDED"


def test_partial_refund_moves_transaction_to_partially_refunded(client, merchant, db_session):
    payment = _create_authorised(client, merchant, amount_paise=10000)
    _capture_full(client, payment)

    partial = client.post(
        f"/api/v1/payments/{payment['id']}/refund",
        json={"amount_paise": 3000},
        headers=op_headers(mock_response="success"),
    )
    assert partial.status_code == 201
    assert partial.json()["state"] == "REFUNDED"  # this attempt itself fully succeeded

    txn = db_session.get(Transaction, uuid.UUID(payment["id"]))
    assert txn.state == "PARTIALLY_REFUNDED"  # parent transaction only partially refunded so far


def test_second_refund_after_partial_is_rejected_pre_existing_state_machine_limitation(client, merchant):
    # Pre-existing, documented limitation (docs/state-machine.md, written
    # before Phase 5): PARTIALLY_REFUNDED has no outgoing transitions at
    # all in TRANSITIONS -- it is currently terminal. A second refund
    # attempt on an already-partially-refunded transaction must therefore
    # be rejected cleanly (409), not silently allowed to bypass the state
    # machine or crash. Multiple sequential partial refunds are flagged in
    # that doc as a future open design question, not implemented here.
    payment = _create_authorised(client, merchant, amount_paise=10000)
    _capture_full(client, payment)
    client.post(
        f"/api/v1/payments/{payment['id']}/refund",
        json={"amount_paise": 3000},
        headers=op_headers(mock_response="success"),
    )

    second = client.post(
        f"/api/v1/payments/{payment['id']}/refund", json={}, headers=op_headers(mock_response="success")
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "INVALID_OPERATION_FOR_STATE"


def test_refund_exceeding_remaining_is_422(client, merchant):
    payment = _create_authorised(client, merchant, amount_paise=10000)
    _capture_full(client, payment)
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/refund",
        json={"amount_paise": 20000},
        headers=op_headers(mock_response="success"),
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "REFUND_AMOUNT_EXCEEDS_REMAINING"


def test_refund_on_wrong_state_is_409(client, merchant):
    payment = _create_authorised(client, merchant)  # AUTHORISED, never captured
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/refund", json={}, headers=op_headers(mock_response="success")
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "INVALID_OPERATION_FOR_STATE"


def test_refund_ambiguous_outcome_leaves_everything_pending(client, merchant, db_session):
    from app.models.idempotency_key import IdempotencyKey

    payment = _create_authorised(client, merchant, amount_paise=10000)
    _capture_full(client, payment)

    key = "idem-" + uuid.uuid4().hex
    resp = client.post(
        f"/api/v1/payments/{payment['id']}/refund", json={}, headers=op_headers(key, "timeout")
    )
    assert resp.status_code == 202
    assert resp.json()["state"] == "REFUND_INITIATED"

    txn = db_session.get(Transaction, uuid.UUID(payment["id"]))
    assert txn.state == "REFUND_INITIATED"
    idem_row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": key})
    assert idem_row.status == "PROCESSING"


def test_second_refund_blocked_while_first_is_pending(client, merchant):
    payment = _create_authorised(client, merchant, amount_paise=10000)
    _capture_full(client, payment)

    first = client.post(
        f"/api/v1/payments/{payment['id']}/refund", json={}, headers=op_headers(mock_response="timeout")
    )
    assert first.status_code == 202  # left at REFUND_INITIATED, unresolved

    second = client.post(
        f"/api/v1/payments/{payment['id']}/refund", json={}, headers=op_headers(mock_response="success")
    )
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "INVALID_OPERATION_FOR_STATE"


def test_list_refunds(client, merchant):
    payment = _create_authorised(client, merchant, amount_paise=10000)
    _capture_full(client, payment)
    client.post(
        f"/api/v1/payments/{payment['id']}/refund",
        json={"amount_paise": 2000},
        headers=op_headers(mock_response="success"),
    )

    resp = client.get(f"/api/v1/payments/{payment['id']}/refunds")
    assert resp.status_code == 200
    refunds = resp.json()
    assert len(refunds) == 1
    assert refunds[0]["amount_paise"] == 2000
    assert refunds[0]["state"] == "REFUNDED"
