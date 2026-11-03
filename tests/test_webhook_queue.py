"""Tests for app/services/webhook_queue.py (the claim/retry/DLQ layer)
and app/worker.py (the standalone process that drives it), complementing
the API-level coverage in tests/test_webhooks_api.py (signature
verification, enqueueing, dedup, amount/currency mismatch, unknown
transactions -- all already covered there).

This file covers what wasn't: exponential backoff timing, DLQ-after-
exhaustion, a transient failure during processing being recorded for
retry rather than lost, a transient failure's later successful retry,
crashed-worker lease recovery (reap_abandoned_webhooks -- see that
function's own docstring for the full design), and -- the categories
that genuinely need real database connections, not the rollback-per-test
fixture -- concurrent workers never double-processing the same queued
event, and a reaper never stealing a row still locked by a live worker.
"""

from __future__ import annotations

import datetime
import uuid

import pytest
from sqlalchemy.orm import Session

from app.db.session import engine
from app.models.webhook_queue import WebhookQueue
from app.services.webhook_queue import (
    LEASE_DURATION_SECONDS,
    claim_next_webhook,
    mark_webhook_completed,
    mark_webhook_failed,
    process_claimed_webhook,
    reap_abandoned_webhooks,
)


def make_queue_item(db_session, **overrides) -> WebhookQueue:
    defaults = dict(
        gateway="razorpay",
        event_id="evt-" + uuid.uuid4().hex,
        payload={
            "event_id": "evt-" + uuid.uuid4().hex,
            "event_type": "payment.authorized",
            "gateway_reference": "mock_razorpay_" + uuid.uuid4().hex[:12],
            "amount_paise": 10000,
            "currency": "INR",
        },
        signature="test-signature",
        status="PENDING",
    )
    defaults.update(overrides)
    item = WebhookQueue(**defaults)
    db_session.add(item)
    db_session.flush()
    return item


# ---------------------------------------------------------------------------
# 1. Exponential backoff
# ---------------------------------------------------------------------------


def test_first_failure_schedules_backoff_and_stays_failed(db_session):
    item = make_queue_item(db_session, status="PROCESSING", max_retries=3)
    before = datetime.datetime.now(datetime.timezone.utc)

    status = mark_webhook_failed(db_session, item.id, "transient error")

    assert status == "FAILED"
    db_session.refresh(item)
    assert item.retry_count == 1
    assert item.status == "FAILED"
    # 2^1 = 2 seconds.
    expected = before + datetime.timedelta(seconds=2)
    assert abs((item.next_retry_at - expected).total_seconds()) < 2


def test_backoff_delay_grows_and_is_capped_at_five_minutes(db_session):
    item = make_queue_item(db_session, status="PROCESSING", max_retries=10)

    for _ in range(2):
        mark_webhook_failed(db_session, item.id, "transient error")
        db_session.refresh(item)
        item.status = "PROCESSING"  # simulate the next claim
        db_session.flush()

    # Third failure: 2^3 = 8 seconds.
    before = datetime.datetime.now(datetime.timezone.utc)
    mark_webhook_failed(db_session, item.id, "transient error")
    db_session.refresh(item)
    assert item.retry_count == 3
    expected = before + datetime.timedelta(seconds=8)
    assert abs((item.next_retry_at - expected).total_seconds()) < 2

    # Push retry_count up near the cap (2^9 = 512s, should clamp to 300s).
    item.retry_count = 8
    item.status = "PROCESSING"
    db_session.flush()
    before = datetime.datetime.now(datetime.timezone.utc)
    mark_webhook_failed(db_session, item.id, "transient error")
    db_session.refresh(item)
    assert item.retry_count == 9
    expected = before + datetime.timedelta(seconds=300)
    assert abs((item.next_retry_at - expected).total_seconds()) < 2


# ---------------------------------------------------------------------------
# 1b. mark_webhook_completed -- not used by process_claimed_webhook (which
# inlines the same update), kept as public API / for manual intervention.
# Tested directly since it's otherwise completely dead code in the test
# suite despite being part of this module's public surface.
# ---------------------------------------------------------------------------


def test_mark_webhook_completed_marks_a_processing_item_done(db_session):
    item = make_queue_item(db_session, status="PROCESSING")

    result = mark_webhook_completed(db_session, item.id)

    assert result is True
    db_session.refresh(item)
    assert item.status == "COMPLETED"
    assert item.processed_at is not None
    assert item.next_retry_at is None
    assert item.error_message is None


def test_mark_webhook_completed_returns_false_for_non_processing_item(db_session):
    item = make_queue_item(db_session, status="PENDING")  # not PROCESSING
    # mark_webhook_completed calls db.rollback() on its "not found" path
    # below -- commit first (in create_savepoint mode this only releases
    # a SAVEPOINT, same as everywhere else in this suite) so that
    # rollback() has a savepoint boundary to return to instead of
    # discarding this still-only-flushed insert entirely.
    db_session.commit()

    result = mark_webhook_completed(db_session, item.id)

    assert result is False
    db_session.refresh(item)
    assert item.status == "PENDING"  # untouched


def test_mark_webhook_completed_returns_false_for_unknown_id(db_session):
    result = mark_webhook_completed(db_session, 2**31 - 1)
    assert result is False


# ---------------------------------------------------------------------------
# 2. DLQ after exhausted retries -- never retried indefinitely
# ---------------------------------------------------------------------------


def test_exhausted_retries_move_to_dlq_not_retried_further(db_session):
    item = make_queue_item(db_session, status="PROCESSING", max_retries=3)

    mark_webhook_failed(db_session, item.id, "attempt 1")
    db_session.refresh(item)
    assert item.status == "FAILED"
    item.status = "PROCESSING"
    db_session.flush()

    mark_webhook_failed(db_session, item.id, "attempt 2")
    db_session.refresh(item)
    assert item.status == "FAILED"
    item.status = "PROCESSING"
    db_session.flush()

    final_status = mark_webhook_failed(db_session, item.id, "attempt 3")
    db_session.refresh(item)

    assert final_status == "DLQ"
    assert item.status == "DLQ"
    assert item.retry_count == 3
    assert item.next_retry_at is None  # never scheduled for another retry

    # A DLQ item is not claimable -- claim_next_webhook's CLAIMABLE_STATUSES
    # is (PENDING, FAILED) only.
    claimed = claim_next_webhook(db_session)
    assert claimed is None or claimed.id != item.id


# ---------------------------------------------------------------------------
# 3. A FAILED item isn't claimable before its backoff window elapses
# ---------------------------------------------------------------------------


def test_claim_skips_item_whose_backoff_has_not_elapsed(db_session):
    make_queue_item(
        db_session,
        status="FAILED",
        retry_count=1,
        next_retry_at=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=5),
    )

    claimed = claim_next_webhook(db_session)
    assert claimed is None


def test_claim_picks_up_item_once_backoff_has_elapsed(db_session):
    item = make_queue_item(
        db_session,
        status="FAILED",
        retry_count=1,
        next_retry_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1),
    )

    claimed = claim_next_webhook(db_session)
    assert claimed is not None
    assert claimed.id == item.id
    assert claimed.status == "PROCESSING"


# ---------------------------------------------------------------------------
# 4. Transient failure during processing: recorded for retry, not lost
# ---------------------------------------------------------------------------


def test_transient_failure_during_processing_is_caught_by_the_worker_and_scheduled_for_retry(monkeypatch):
    """app.worker.process_one_queued_webhook (not process_claimed_webhook
    directly) is what's responsible for catching an unexpected exception
    mid-processing and turning it into a retry -- this is the behavior
    that prevents a bug or a brief DB hiccup from either crashing the
    worker process or leaving the item stuck PROCESSING forever.

    Uses a REAL, separately-committed connection, not the rollback-per-
    test `db_session` fixture: app.worker.process_one_queued_webhook opens
    its OWN connection via SessionLocal() (exactly as it does in
    production -- it must, since the real worker is a separate process
    with no request-scoped session to inject), which cannot see another
    connection's uncommitted SAVEPOINT. webhook_queue is NOT one of the
    trigger-protected append-only tables (see migration 729c4f4a4d44's own
    comment), so this test cleans up completely after itself.
    """
    import app.worker as worker_module

    setup_session = Session(bind=engine)
    try:
        item = WebhookQueue(
            gateway="razorpay",
            event_id="evt-transient-" + uuid.uuid4().hex,
            payload={"event_id": "evt-x", "event_type": "payment.authorized",
                     "gateway_reference": "mock_razorpay_x", "amount_paise": 10000, "currency": "INR"},
            signature="test-signature",
            status="PENDING",
        )
        setup_session.add(item)
        setup_session.commit()
        item_id = item.id
    finally:
        setup_session.close()

    def _boom(db, webhook_id):
        raise RuntimeError("simulated transient failure (e.g. a DB hiccup)")

    monkeypatch.setattr(worker_module, "process_claimed_webhook", _boom)

    try:
        processed = worker_module.process_one_queued_webhook()
        assert processed is True

        verify_session = Session(bind=engine)
        try:
            refreshed = verify_session.get(WebhookQueue, item_id)
            assert refreshed.status == "FAILED"  # not stuck PROCESSING, not silently dropped
            assert refreshed.retry_count == 1
            assert "simulated transient failure" in refreshed.error_message
            assert refreshed.next_retry_at is not None  # scheduled for retry, not abandoned
        finally:
            verify_session.close()
    finally:
        cleanup = Session(bind=engine)
        try:
            cleanup.execute(WebhookQueue.__table__.delete().where(WebhookQueue.id == item_id))
            cleanup.commit()
        finally:
            cleanup.close()


def test_transient_failure_then_later_successful_retry(db_session, make_transaction):
    """The realistic version of FS-06-adjacent out-of-order delivery: a
    webhook arrives for a transaction that doesn't exist YET (e.g. it
    arrives before the synchronous payment-creation response finishes),
    fails with 'no matching transaction,' and later succeeds once the
    transaction exists and the item is retried.
    """
    ref = "mock_razorpay_" + uuid.uuid4().hex[:12]
    item = make_queue_item(
        db_session,
        payload={
            "event_id": "evt-" + uuid.uuid4().hex,
            "event_type": "payment.authorized",
            "gateway_reference": ref,
            "amount_paise": 10000,
            "currency": "INR",
        },
    )

    claimed = claim_next_webhook(db_session)
    assert claimed is not None and claimed.id == item.id
    result = process_claimed_webhook(db_session, item.id)
    db_session.refresh(item)
    assert result == "FAILED"
    assert item.status == "FAILED"
    assert item.retry_count == 1

    # The transaction now exists (e.g. the synchronous API call finally
    # finished) -- make it claimable again and retry.
    item.next_retry_at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1)
    db_session.flush()
    txn = make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference=ref, amount_paise=10000)

    claimed_again = claim_next_webhook(db_session)
    assert claimed_again is not None and claimed_again.id == item.id
    result2 = process_claimed_webhook(db_session, item.id)
    assert result2 == "COMPLETED"

    db_session.refresh(item)
    db_session.refresh(txn)
    assert item.status == "COMPLETED"
    assert txn.state == "AUTHORISED"


# ---------------------------------------------------------------------------
# 5. Concurrent workers never double-process the same event
#
# Requires two genuinely independent database connections/transactions to
# meaningfully exercise SELECT ... FOR UPDATE SKIP LOCKED -- a single
# connection's SAVEPOINT (the rollback-per-test fixture used everywhere
# else) can't simulate real cross-connection lock contention, same
# constraint documented on tests/test_state_machine.py's concurrency
# test. UNLIKE that test, webhook_queue is not one of the trigger-
# protected append-only tables (see migration 729c4f4a4d44's own
# comment), so this test cleans up completely after itself -- no
# permanent residue, no need to deselect it from the default suite.
# ---------------------------------------------------------------------------


def test_concurrent_claims_never_return_the_same_item_twice():
    import threading

    setup_session = Session(bind=engine)
    item_ids: list[int] = []
    try:
        for _ in range(6):
            item = WebhookQueue(
                gateway="razorpay",
                event_id="evt-concurrency-" + uuid.uuid4().hex,
                payload={"event_id": "evt-x", "event_type": "payment.authorized",
                         "gateway_reference": "mock_razorpay_x", "amount_paise": 10000, "currency": "INR"},
                signature="test-signature",
                status="PENDING",
            )
            setup_session.add(item)
            setup_session.flush()
            item_ids.append(item.id)
        setup_session.commit()
    finally:
        setup_session.close()

    claimed_ids: list[int] = []
    claimed_lock = threading.Lock()
    barrier = threading.Barrier(6)

    def worker():
        session = Session(bind=engine)
        try:
            barrier.wait(timeout=5)
            item = claim_next_webhook(session)
            if item is not None:
                with claimed_lock:
                    claimed_ids.append(item.id)
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    # Exactly 6 claims, all for DISTINCT items -- no two threads ever
    # claimed the same row, even though all 6 raced for the same 6-row
    # pool at (as close as threading allows) the same instant.
    assert len(claimed_ids) == 6, f"expected 6 successful claims, got: {claimed_ids}"
    assert len(set(claimed_ids)) == 6, f"a row was claimed more than once: {claimed_ids}"
    assert set(claimed_ids) == set(item_ids)

    cleanup = Session(bind=engine)
    try:
        cleanup.execute(WebhookQueue.__table__.delete().where(WebhookQueue.id.in_(item_ids)))
        cleanup.commit()
    finally:
        cleanup.close()


# ---------------------------------------------------------------------------
# 6. Crashed-worker lease recovery (reap_abandoned_webhooks)
#
# See reap_abandoned_webhooks()'s own docstring in
# app/services/webhook_queue.py for the full design. Tests 1-3 and 5-6
# below use the rollback-per-test `db_session` fixture (single-connection
# SAVEPOINTs are sufficient for them -- no real cross-connection locking
# is being exercised). Test 4 is the one that genuinely needs two real,
# independent connections, same constraint as every other real-locking
# test in this project -- see that test's own comment.
# ---------------------------------------------------------------------------


def test_claim_next_webhook_sets_a_lease_deadline(db_session):
    item = make_queue_item(db_session, status="PENDING")
    before = datetime.datetime.now(datetime.timezone.utc)

    claimed = claim_next_webhook(db_session)

    assert claimed is not None and claimed.id == item.id
    assert claimed.status == "PROCESSING"
    assert claimed.next_retry_at is not None
    expected = before + datetime.timedelta(seconds=LEASE_DURATION_SECONDS)
    assert abs((claimed.next_retry_at - expected).total_seconds()) < 2


def test_reap_recovers_a_lease_expired_processing_item_with_backoff(db_session):
    item = make_queue_item(
        db_session,
        status="PROCESSING",
        retry_count=0,
        max_retries=3,
        next_retry_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1),
    )

    reaped = reap_abandoned_webhooks(db_session)

    assert reaped is True
    db_session.refresh(item)
    assert item.status == "FAILED"  # not exhausted yet -- scheduled for retry, not DLQ
    assert item.retry_count == 1  # incremented exactly once
    assert item.error_message is not None and "Abandoned" in item.error_message
    assert item.next_retry_at is not None
    assert item.next_retry_at > datetime.datetime.now(datetime.timezone.utc)  # real backoff applied


def test_reap_leaves_an_unexpired_lease_processing_item_untouched(db_session):
    item = make_queue_item(
        db_session,
        status="PROCESSING",
        retry_count=0,
        next_retry_at=datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=1),
    )
    db_session.commit()  # see module note on rollback() needing a savepoint to return to

    reaped = reap_abandoned_webhooks(db_session)

    assert reaped is False
    db_session.refresh(item)
    assert item.status == "PROCESSING"  # untouched -- still within its lease
    assert item.retry_count == 0


def test_reap_sends_an_exhausted_item_to_dlq(db_session):
    item = make_queue_item(
        db_session,
        status="PROCESSING",
        retry_count=2,  # one more failure reaches max_retries=3
        max_retries=3,
        next_retry_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1),
    )

    reaped = reap_abandoned_webhooks(db_session)

    assert reaped is True
    db_session.refresh(item)
    assert item.status == "DLQ"
    assert item.retry_count == 3  # incremented exactly once, to the limit
    assert item.next_retry_at is None  # never scheduled for another retry


def test_reap_treats_null_lease_processing_item_as_immediately_eligible(db_session):
    """Backward compatibility: a PROCESSING row claimed by a worker from
    BEFORE this lease feature existed never had next_retry_at set at all.
    Such a row must self-heal on the very first reap pass after this code
    is deployed -- no manual data fix needed.
    """
    item = make_queue_item(db_session, status="PROCESSING", retry_count=0, next_retry_at=None)

    reaped = reap_abandoned_webhooks(db_session)

    assert reaped is True
    db_session.refresh(item)
    assert item.status == "FAILED"
    assert item.retry_count == 1


def test_zombie_worker_completion_after_reap_is_a_safe_no_op(db_session):
    """Simulates a worker that was reaped (its item moved to FAILED by
    another worker) but is not actually dead -- e.g. a long GC pause --
    and eventually tries to finish the item anyway. Both
    process_claimed_webhook() and mark_webhook_completed()'s own
    pre-existing `WHERE status == 'PROCESSING'` guards (unchanged by this
    feature) must make this a clean no-op: no double state transition, no
    double retry-count increment, no corruption.
    """
    ref = "mock_razorpay_" + uuid.uuid4().hex[:12]
    item = make_queue_item(
        db_session,
        status="PROCESSING",
        retry_count=0,
        next_retry_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=1),
        payload={
            "event_id": "evt-" + uuid.uuid4().hex,
            "event_type": "payment.authorized",
            "gateway_reference": ref,
            "amount_paise": 10000,
            "currency": "INR",
        },
    )
    webhook_id = item.id

    # Another worker reaps it first.
    reaped = reap_abandoned_webhooks(db_session)
    assert reaped is True
    db_session.refresh(item)
    assert item.status == "FAILED"
    assert item.retry_count == 1

    # The "zombie" original worker now tries to finish the SAME item,
    # unaware it was reaped.
    result = process_claimed_webhook(db_session, webhook_id)
    assert result == "NOT_FOUND_OR_NOT_PROCESSING"

    completed = mark_webhook_completed(db_session, webhook_id)
    assert completed is False

    # State is exactly what the reaper left it as -- the zombie's late
    # attempts changed nothing.
    db_session.refresh(item)
    assert item.status == "FAILED"
    assert item.retry_count == 1  # NOT double-incremented


# ---------------------------------------------------------------------------
# 7. Reap never steals a row still locked by a genuinely live worker,
# regardless of what the lease timestamp claims -- requires two real,
# independent connections (see module-level comment above and the
# concurrent-claims test earlier in this file for why).
# ---------------------------------------------------------------------------


def test_reap_never_steals_a_row_locked_by_a_live_transaction():
    setup_session = Session(bind=engine)
    try:
        item = WebhookQueue(
            gateway="razorpay",
            event_id="evt-reap-lock-" + uuid.uuid4().hex,
            payload={"event_id": "evt-x", "event_type": "payment.authorized",
                     "gateway_reference": "mock_razorpay_x", "amount_paise": 10000, "currency": "INR"},
            signature="test-signature",
            status="PROCESSING",
            # Lease already looks expired by the clock -- simulates a
            # worker that's taking unusually (but not infinitely) long.
            next_retry_at=datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=5),
        )
        setup_session.add(item)
        setup_session.commit()
        item_id = item.id
    finally:
        setup_session.close()

    # Connection A: simulates the still-alive "slow" worker -- locks the
    # row and DELIBERATELY does not commit yet.
    conn_a = Session(bind=engine)
    try:
        from sqlalchemy import select as sa_select

        locked = conn_a.execute(
            sa_select(WebhookQueue).where(WebhookQueue.id == item_id).with_for_update()
        ).scalar_one()
        assert locked.status == "PROCESSING"

        # Connection B: a reaper, running concurrently, must find nothing
        # to reap -- the row is still genuinely locked, lease timestamp
        # notwithstanding.
        conn_b = Session(bind=engine)
        try:
            reaped_while_locked = reap_abandoned_webhooks(conn_b)
            assert reaped_while_locked is False
        finally:
            conn_b.close()

        # Connection A "finishes" (commits) -- releasing its lock.
        conn_a.commit()
    finally:
        conn_a.close()

    # NOW a reaper can legitimately recover it -- the original
    # transaction has genuinely ended.
    conn_c = Session(bind=engine)
    try:
        reaped_after_release = reap_abandoned_webhooks(conn_c)
        assert reaped_after_release is True
    finally:
        conn_c.close()

    verify_session = Session(bind=engine)
    try:
        final = verify_session.get(WebhookQueue, item_id)
        assert final.status == "FAILED"
        assert final.retry_count == 1  # reaped exactly once, not twice
    finally:
        verify_session.close()

    cleanup = Session(bind=engine)
    try:
        cleanup.execute(WebhookQueue.__table__.delete().where(WebhookQueue.id == item_id))
        cleanup.commit()
    finally:
        cleanup.close()
