"""Tests for POST /api/v1/reconciliation/trigger and
GET /api/v1/reconciliation/reports/{run_id} (app/api/reconciliation.py).
"""

import datetime
import uuid

from sqlalchemy import update

from app.models.transaction import Transaction


def backdate(db_session, txn_id, minutes=10):
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
    db_session.execute(update(Transaction).where(Transaction.id == txn_id).values(updated_at=past))
    db_session.flush()


def test_trigger_resolves_stale_transaction_and_returns_counts(client, db_session, make_transaction):
    txn = make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference="mock_razorpay_abc")
    backdate(db_session, txn.id)

    resp = client.post("/api/v1/reconciliation/trigger", headers={"X-Mock-Response": "success"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["examined"] == 1
    assert body["resolved"] == 1
    assert body["escalated"] == 0
    assert str(txn.id) in body["transaction_ids"]

    db_session.refresh(txn)
    assert txn.state == "AUTHORISED"


def test_trigger_defaults_to_success_when_no_mock_header_given(client, db_session, make_transaction):
    txn = make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference="mock_razorpay_abc")
    backdate(db_session, txn.id)

    resp = client.post("/api/v1/reconciliation/trigger")
    assert resp.status_code == 200
    assert resp.json()["resolved"] == 1


def test_report_returns_logged_entries(client, db_session, make_transaction):
    txn = make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference="mock_razorpay_abc")
    backdate(db_session, txn.id)

    trigger = client.post("/api/v1/reconciliation/trigger", headers={"X-Mock-Response": "success"})
    run_id = trigger.json()["run_id"]

    report = client.get(f"/api/v1/reconciliation/reports/{run_id}")
    assert report.status_code == 200
    body = report.json()
    assert body["run_id"] == run_id
    assert len(body["entries"]) == 1
    entry = body["entries"][0]
    assert entry["transaction_id"] == str(txn.id)
    assert entry["internal_state"] == "AUTH_INITIATED"
    assert entry["resolution"] == "resolved_success"


def test_report_for_unknown_run_id_is_404(client):
    resp = client.get(f"/api/v1/reconciliation/reports/{uuid.uuid4()}")
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "RECONCILIATION_RUN_NOT_FOUND"
