"""Tests for app/services/reconciliation.py.

`make_transaction` creates fresh rows (updated_at = now()), so most tests
backdate `updated_at` directly via a raw UPDATE (transactions has no
append-only trigger, unlike transaction_state_log) to simulate staleness
without waiting in real time.
"""

import datetime
import threading
import uuid

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.session import engine
from app.gateways.base import MockControl
from app.models.merchant import Merchant
from app.models.reconciliation_log import ReconciliationLog
from app.models.transaction import Transaction
from app.services.reconciliation import ReconciliationEngine

engine_obj = ReconciliationEngine()


def backdate(db_session, txn, minutes=10):
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=minutes)
    db_session.execute(update(Transaction).where(Transaction.id == txn.id).values(updated_at=past))
    db_session.flush()


# ---------------------------------------------------------------------------
# 1. Finding stale transactions
# ---------------------------------------------------------------------------


def test_fresh_transaction_is_not_stale(db_session, make_transaction):
    txn = make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference="ref-1")
    ids = engine_obj.find_stale_transaction_ids(db_session, stale_after=datetime.timedelta(minutes=5))
    assert txn.id not in ids


def test_backdated_transaction_is_stale(db_session, make_transaction):
    txn = make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference="ref-2")
    backdate(db_session, txn, minutes=10)
    ids = engine_obj.find_stale_transaction_ids(db_session, stale_after=datetime.timedelta(minutes=5))
    assert txn.id in ids


def test_terminal_state_is_never_stale_regardless_of_age(db_session, make_transaction):
    txn = make_transaction(state="AUTHORISED", gateway="razorpay", gateway_reference="ref-3")
    backdate(db_session, txn, minutes=60)
    ids = engine_obj.find_stale_transaction_ids(db_session, stale_after=datetime.timedelta(minutes=5))
    assert txn.id not in ids


# ---------------------------------------------------------------------------
# 2. run() -- resolution
# ---------------------------------------------------------------------------


def test_run_resolves_stale_auth_initiated_to_authorised(db_session, make_transaction):
    txn = make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference="mock_razorpay_abc")
    backdate(db_session, txn, minutes=10)

    result = engine_obj.run(db_session, default_mock=MockControl(response="success"))
    assert result.examined == 1
    assert result.resolved == 1
    assert result.escalated == 0

    db_session.refresh(txn)
    assert txn.state == "AUTHORISED"

    log = db_session.execute(
        select(ReconciliationLog).where(ReconciliationLog.transaction_id == txn.id)
    ).scalar_one()
    assert log.run_id == result.run_id
    assert log.internal_state == "AUTH_INITIATED"
    assert log.resolution == "resolved_success"
    assert log.discrepancy_type is None


def test_run_resolves_stale_auth_initiated_to_auth_failed(db_session, make_transaction):
    txn = make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference="mock_razorpay_abc")
    backdate(db_session, txn, minutes=10)

    result = engine_obj.run(db_session, default_mock=MockControl(response="decline"))
    assert result.resolved == 1

    db_session.refresh(txn)
    assert txn.state == "AUTH_FAILED"


def test_run_resolves_stale_capture_initiated(db_session, make_transaction):
    txn = make_transaction(
        state="CAPTURE_INITIATED", gateway="razorpay", gateway_reference="mock_razorpay_abc", amount_paise=5000
    )
    backdate(db_session, txn, minutes=10)

    result = engine_obj.run(db_session, default_mock=MockControl(response="success"))
    assert result.resolved == 1

    db_session.refresh(txn)
    assert txn.state == "CAPTURED"


# ---------------------------------------------------------------------------
# 3. run() -- escalation (the critical safety behavior)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mock_response", ["timeout", "server-error", "rate-limit", "unrecognized-value"])
def test_run_escalates_ambiguous_outcomes_without_changing_state(db_session, make_transaction, mock_response):
    txn = make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference="mock_razorpay_abc")
    backdate(db_session, txn, minutes=10)

    result = engine_obj.run(db_session, default_mock=MockControl(response=mock_response))
    assert result.resolved == 0
    assert result.escalated == 1

    db_session.refresh(txn)
    assert txn.state == "AUTH_INITIATED"  # never touched

    log = db_session.execute(
        select(ReconciliationLog).where(ReconciliationLog.transaction_id == txn.id)
    ).scalar_one()
    assert log.discrepancy_type == "STILL_UNRESOLVED"
    assert log.resolution == "escalated_for_manual_review"


def test_run_void_initiated_confirmed_failure_logs_without_crashing(db_session, make_transaction):
    # VOID_INITIATED has no _FAILED transition -- must not raise, must log
    # a non-transition event instead (see _STALE_STATE_RESOLUTION).
    txn = make_transaction(state="VOID_INITIATED", gateway="razorpay", gateway_reference="mock_razorpay_abc")
    backdate(db_session, txn, minutes=10)

    result = engine_obj.run(db_session, default_mock=MockControl(response="decline"))
    assert result.resolved == 1  # confirmed, just no transition exists for it

    db_session.refresh(txn)
    assert txn.state == "VOID_INITIATED"  # correctly stays put, no crash


# ---------------------------------------------------------------------------
# 4. verify_settlement() -- FS-11
# ---------------------------------------------------------------------------


def test_verify_settlement_flags_anomaly_without_touching_state_or_refunding(db_session, make_transaction):
    txn = make_transaction(
        state="CAPTURED", gateway="razorpay", gateway_reference="mock_razorpay_abc", amount_paise=10000
    )

    result = engine_obj.verify_settlement(
        db_session, [txn.id], default_mock=MockControl(response="decline")
    )
    assert result.anomalies == 1
    assert result.resolved == 0

    db_session.refresh(txn)
    assert txn.state == "CAPTURED"  # untouched -- no automatic refund, no state change

    log = db_session.execute(
        select(ReconciliationLog).where(ReconciliationLog.transaction_id == txn.id)
    ).scalar_one()
    assert log.discrepancy_type == "SETTLEMENT_MISMATCH_CAPTURED_BUT_GATEWAY_FAILED"
    assert log.resolution == "flagged_for_human_review"


def test_verify_settlement_confirms_match_as_non_anomaly(db_session, make_transaction):
    txn = make_transaction(
        state="CAPTURED", gateway="razorpay", gateway_reference="mock_razorpay_abc", amount_paise=10000
    )

    result = engine_obj.verify_settlement(
        db_session, [txn.id], default_mock=MockControl(response="success")
    )
    assert result.anomalies == 0
    assert result.resolved == 1

    log = db_session.execute(
        select(ReconciliationLog).where(ReconciliationLog.transaction_id == txn.id)
    ).scalar_one()
    assert log.discrepancy_type is None
    assert log.resolution == "confirmed_matches"


def test_verify_settlement_ignores_non_captured_transactions(db_session, make_transaction):
    txn = make_transaction(state="AUTHORISED", gateway="razorpay", gateway_reference="ref")
    result = engine_obj.verify_settlement(db_session, [txn.id])
    assert result.examined == 0


# ---------------------------------------------------------------------------
# 5. Concurrency -- SKIP LOCKED prevents duplicate processing
# ---------------------------------------------------------------------------


def test_concurrent_reconciliation_runs_never_double_process_the_same_transaction():
    setup_session = Session(bind=engine)
    try:
        m = Merchant(name="Reconciliation concurrency test (cleaned up)", api_key_hash="h-" + uuid.uuid4().hex)
        setup_session.add(m)
        setup_session.flush()  # populates m.id

        txn = Transaction(
            merchant_id=m.id,
            merchant_order_id="reconcile-concurrency-" + uuid.uuid4().hex,
            amount_paise=10000, currency="INR", state="AUTH_INITIATED", gateway="razorpay",
            gateway_reference="mock_razorpay_concurrency",
        )
        setup_session.add(txn)
        setup_session.flush()
        past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
        setup_session.execute(update(Transaction).where(Transaction.id == txn.id).values(updated_at=past))
        setup_session.commit()
        transaction_id = txn.id
    finally:
        setup_session.close()

    results: dict[str, object] = {}
    barrier = threading.Barrier(2)

    def worker(label: str):
        session = Session(bind=engine)
        try:
            barrier.wait(timeout=5)
            r = engine_obj.run(
                session, default_mock=MockControl(response="success"), stale_after=datetime.timedelta(minutes=5)
            )
            results[label] = r.examined  # 1 if this worker claimed the row, 0 if skipped
        finally:
            session.close()

    t1 = threading.Thread(target=worker, args=("A",))
    t2 = threading.Thread(target=worker, args=("B",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    examined_counts = list(results.values())
    assert sum(examined_counts) == 1, f"expected exactly one worker to process the row, got: {results}"

    verify_session = Session(bind=engine)
    try:
        final = verify_session.get(Transaction, transaction_id)
        assert final.state == "AUTHORISED"  # resolved exactly once, not corrupted by a race
    finally:
        # Cleanup: reconciliation_log/transaction_state_log rows reference
        # this transaction and can't be deleted (append-only trigger /
        # FK), same documented limitation as the state machine's own
        # concurrency test -- leaving clearly-named permanent rows.
        verify_session.close()
