"""Tests for app/services/idempotency.py.

Most tests use the same rollback-per-test fixtures as test_state_machine.py
(see tests/conftest.py) and leave zero residue. The one exception is the
concurrency test, which -- unlike the state machine's equivalent -- CAN be
fully cleaned up afterward: idempotency_keys has no audit-immutability
trigger (only transaction_state_log/processed_webhook_events do), so a
plain DELETE at the end of that test removes every trace of it.
"""

import threading
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import IdempotencyKeyConflictError, IdempotencyKeyInProgressError
from app.db.session import engine
from app.models.idempotency_key import IdempotencyKey
from app.models.merchant import Merchant
from app.services.idempotency import IdempotencyService

svc = IdempotencyService()

SAMPLE_REQUEST = {"amount_paise": 10000, "currency": "INR", "merchant_order_id": "order-1"}
DIFFERENT_REQUEST = {"amount_paise": 99999, "currency": "INR", "merchant_order_id": "order-1"}


@pytest.fixture
def second_merchant(db_session) -> Merchant:
    m = Merchant(name="Second Test Merchant (rolled back)", api_key_hash="hash-" + uuid.uuid4().hex)
    db_session.add(m)
    db_session.flush()
    return m


# ---------------------------------------------------------------------------
# 1. New key accepted
# ---------------------------------------------------------------------------


def test_new_key_is_accepted(db_session, merchant):
    result = svc.begin(db_session, merchant.id, "key-1", SAMPLE_REQUEST)
    assert result.outcome == "proceed"
    assert result.is_retry_of_failed is False
    assert len(result.request_hash) == 64  # sha256 hex digest

    row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": "key-1"})
    assert row.status == "PROCESSING"
    assert row.request_hash == result.request_hash


# ---------------------------------------------------------------------------
# 2. Identical retry returns cached result
# ---------------------------------------------------------------------------


def test_identical_retry_returns_cached_result(db_session, merchant):
    svc.begin(db_session, merchant.id, "key-2", SAMPLE_REQUEST)
    svc.complete(db_session, merchant.id, "key-2", response_code=201, response_body={"id": "txn_abc"})

    retry = svc.begin(db_session, merchant.id, "key-2", SAMPLE_REQUEST)

    assert retry.outcome == "cached"
    assert retry.response_code == 201
    assert retry.response_body == {"id": "txn_abc"}


# ---------------------------------------------------------------------------
# 3. Reuse of a key with different request data
# ---------------------------------------------------------------------------


def test_reuse_with_different_data_raises_conflict(db_session, merchant):
    svc.begin(db_session, merchant.id, "key-3", SAMPLE_REQUEST)
    svc.complete(db_session, merchant.id, "key-3", response_code=201, response_body={"id": "txn_1"})

    with pytest.raises(IdempotencyKeyConflictError) as exc_info:
        svc.begin(db_session, merchant.id, "key-3", DIFFERENT_REQUEST)

    assert exc_info.value.key == "key-3"
    assert exc_info.value.merchant_id == merchant.id

    # Must NOT have returned/cached the unrelated earlier response anywhere.
    row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": "key-3"})
    assert row.response_body == {"id": "txn_1"}  # untouched by the rejected attempt


# ---------------------------------------------------------------------------
# 4. Concurrent duplicate requests (real commits; cleaned up afterward)
# ---------------------------------------------------------------------------


def test_concurrent_duplicate_requests_only_one_proceeds():
    setup_session = Session(bind=engine)
    try:
        m = Merchant(name="Idempotency concurrency test (cleaned up)", api_key_hash="h-" + uuid.uuid4().hex)
        setup_session.add(m)
        setup_session.commit()
        merchant_id = m.id
    finally:
        setup_session.close()

    key = "concurrent-key-" + uuid.uuid4().hex
    results: dict[str, object] = {}
    barrier = threading.Barrier(2)

    def attempt(label: str):
        session = Session(bind=engine)
        try:
            barrier.wait(timeout=5)
            try:
                result = svc.begin(session, merchant_id, key, SAMPLE_REQUEST)
                results[label] = ("proceed", result.outcome)
            except IdempotencyKeyInProgressError:
                results[label] = ("in_progress", None)
        finally:
            session.close()

    t1 = threading.Thread(target=attempt, args=("A",))
    t2 = threading.Thread(target=attempt, args=("B",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    outcomes = list(results.values())
    proceeded = [o for o in outcomes if o[0] == "proceed"]
    blocked = [o for o in outcomes if o[0] == "in_progress"]
    assert len(proceeded) == 1, f"expected exactly 1 to proceed, got: {outcomes}"
    assert len(blocked) == 1, f"expected exactly 1 to be blocked, got: {outcomes}"

    # Cleanup: idempotency_keys has no audit trigger, so this is a real,
    # permanent delete -- no residue left behind by this test.
    cleanup_session = Session(bind=engine)
    try:
        cleanup_session.execute(
            IdempotencyKey.__table__.delete().where(IdempotencyKey.merchant_id == merchant_id)
        )
        cleanup_session.execute(Merchant.__table__.delete().where(Merchant.id == merchant_id))
        cleanup_session.commit()
    finally:
        cleanup_session.close()


# ---------------------------------------------------------------------------
# 5. Failure and interruption behavior
# ---------------------------------------------------------------------------


def test_confirmed_failure_allows_retry(db_session, merchant):
    svc.begin(db_session, merchant.id, "key-5a", SAMPLE_REQUEST)
    svc.fail(db_session, merchant.id, "key-5a", response_code=502, response_body={"error": "gateway_error"})

    retry = svc.begin(db_session, merchant.id, "key-5a", SAMPLE_REQUEST)

    assert retry.outcome == "proceed"
    assert retry.is_retry_of_failed is True
    row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": "key-5a"})
    assert row.status == "PROCESSING"  # reclaimed for a fresh attempt


def test_interrupted_request_does_not_allow_blind_retry(db_session, merchant):
    # Simulate a crash: begin() succeeds, but neither complete() nor fail()
    # is ever called (the "work" is interrupted before the outcome is known).
    first = svc.begin(db_session, merchant.id, "key-5b", SAMPLE_REQUEST)
    assert first.outcome == "proceed"

    # The row is still PROCESSING -- the service must NOT treat this as a
    # confirmed failure and must NOT silently allow a second attempt to
    # proceed (that would risk a double payment if the first attempt
    # actually succeeded before whatever interrupted it).
    with pytest.raises(IdempotencyKeyInProgressError):
        svc.begin(db_session, merchant.id, "key-5b", SAMPLE_REQUEST)

    row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": "key-5b"})
    assert row.status == "PROCESSING"  # unchanged -- outcome remains genuinely unknown


# ---------------------------------------------------------------------------
# 6. Merchant scoping
# ---------------------------------------------------------------------------


def test_same_key_different_merchants_are_independent(db_session, merchant, second_merchant):
    result_a = svc.begin(db_session, merchant.id, "shared-key", SAMPLE_REQUEST)
    result_b = svc.begin(db_session, second_merchant.id, "shared-key", SAMPLE_REQUEST)

    assert result_a.outcome == "proceed"
    assert result_b.outcome == "proceed"  # not blocked by merchant A's identical key

    row_a = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": "shared-key"})
    row_b = db_session.get(IdempotencyKey, {"merchant_id": second_merchant.id, "key": "shared-key"})
    assert row_a is not None and row_b is not None
    assert row_a.merchant_id != row_b.merchant_id


# ---------------------------------------------------------------------------
# 7. Database uniqueness conflicts (independent of the service)
# ---------------------------------------------------------------------------


def test_database_primary_key_rejects_duplicate_insert(db_session, merchant):
    # Direct proof the composite PK itself is what makes the service safe,
    # independent of the service's own ON CONFLICT handling.
    from sqlalchemy.exc import IntegrityError

    row1 = IdempotencyKey(merchant_id=merchant.id, key="pk-test", request_hash="a" * 64)
    db_session.add(row1)
    db_session.flush()

    row2 = IdempotencyKey(merchant_id=merchant.id, key="pk-test", request_hash="b" * 64)
    db_session.add(row2)
    with pytest.raises(IntegrityError, match="idempotency_keys_pkey"):
        db_session.flush()


# ---------------------------------------------------------------------------
# 8. Safe handling of in-progress requests (error content, distinct from #5b)
# ---------------------------------------------------------------------------


def test_in_progress_error_identifies_the_key(db_session, merchant):
    svc.begin(db_session, merchant.id, "key-8", SAMPLE_REQUEST)

    with pytest.raises(IdempotencyKeyInProgressError) as exc_info:
        svc.begin(db_session, merchant.id, "key-8", SAMPLE_REQUEST)

    assert exc_info.value.key == "key-8"
    assert exc_info.value.merchant_id == merchant.id
    assert "already being processed" in str(exc_info.value)
