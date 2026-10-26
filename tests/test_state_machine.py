"""Tests for app/services/state_machine.py against the real database.

See tests/conftest.py for the isolation strategy (rollback-per-test via
SAVEPOINT) used by every test here except test_concurrent_transition_attempts,
which is documented separately below.
"""

import threading
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import InvalidStateTransitionException, TransactionNotFoundError
from app.db.session import engine
from app.models.merchant import Merchant
from app.models.transaction import Transaction
from app.models.transaction_state_log import TransactionStateLog
from app.services.state_machine import TRANSITIONS, TransactionStateMachine, _RESERVED_EVENT_NAMES

sm = TransactionStateMachine()


# ---------------------------------------------------------------------------
# 1. Every documented valid transition (27 of them)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "from_state, event, expected_to_state",
    [(fs, ev, ts) for (fs, ev), ts in TRANSITIONS.items()],
)
def test_valid_transition(db_session, make_transaction, from_state, event, expected_to_state):
    txn = make_transaction(state=from_state)

    result = sm.transition(db_session, txn.id, event, created_by="test")

    assert result.state == expected_to_state
    assert result.version == 2  # started at server_default 1, bumped once

    log = db_session.execute(
        select(TransactionStateLog).where(TransactionStateLog.transaction_id == txn.id)
    ).scalar_one()
    assert log.from_state == from_state
    assert log.to_state == expected_to_state
    assert log.event == event


# ---------------------------------------------------------------------------
# 2. Invalid transitions (classic bugs this design exists to prevent)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "from_state, event",
    [
        ("CREATED", "REFUNDED"),  # skips auth+capture entirely (PDF A2.1 example, FS-15)
        ("AUTH_INITIATED", "CAPTURED"),  # skips AUTHORISED
        ("FAILED", "CAPTURE_INITIATED"),  # terminal state
        ("CAPTURED", "AUTH_INITIATED"),  # states don't move backwards
        ("CREATED", "CAPTURED"),  # wildly out of order
        ("AUTHORISED", "REFUNDED"),  # skips capture
    ],
)
def test_invalid_transition_is_rejected(db_session, make_transaction, from_state, event):
    txn = make_transaction(state=from_state)

    with pytest.raises(InvalidStateTransitionException) as exc_info:
        sm.transition(db_session, txn.id, event, created_by="test")

    assert exc_info.value.from_state == from_state
    assert exc_info.value.attempted_event == event

    # State must be unchanged.
    db_session.refresh(txn)
    assert txn.state == from_state


# ---------------------------------------------------------------------------
# 3. Terminal states reject every known event
# ---------------------------------------------------------------------------

TERMINAL_STATES = [
    "REFUNDED", "FAILED", "VOIDED", "ABANDONED", "AUTH_EXPIRED",
    "PARTIALLY_REFUNDED", "REFUND_FAILED",
]
ALL_KNOWN_EVENTS = sorted({event for (_, event) in TRANSITIONS})


@pytest.mark.parametrize("terminal_state", TERMINAL_STATES)
def test_terminal_state_rejects_all_known_events(db_session, make_transaction, terminal_state):
    txn = make_transaction(state=terminal_state)
    for event in ALL_KNOWN_EVENTS:
        with pytest.raises(InvalidStateTransitionException):
            sm.transition(db_session, txn.id, event, created_by="test")
    db_session.refresh(txn)
    assert txn.state == terminal_state


# ---------------------------------------------------------------------------
# 4. Unknown states
# ---------------------------------------------------------------------------


def test_bogus_state_cannot_even_be_persisted(db_session, make_transaction):
    # Tried, initially, to test the state machine's handling of an "unknown
    # state" by writing a bogus value into a real transaction row and then
    # calling transition() on it. That test was wrong: the transactions
    # table's own ck_transactions_state CHECK constraint rejects the write
    # before it ever reaches the state machine (IntegrityError on flush) --
    # defense-in-depth working exactly as designed. This test documents
    # that fact directly, and the two tests below cover "unknown state"
    # handling at the level where it can actually occur: the pure
    # (state, event) -> state lookup, independent of persistence.
    from sqlalchemy.exc import IntegrityError

    txn = make_transaction(state="CREATED")
    txn.state = "BOGUS_UNKNOWN_STATE"  # fits VARCHAR(30), but not in the CHECK list
    with pytest.raises(IntegrityError, match="ck_transactions_state"):
        db_session.flush()


def test_valid_events_from_unwired_known_state_is_empty():
    # DISPUTE_OPENED is a recognised state (allowed by the DB CHECK
    # constraint) but deliberately has no transitions wired, per
    # docs/state-machine.md.
    assert TransactionStateMachine.valid_events_from("DISPUTE_OPENED") == []


def test_valid_events_from_arbitrary_unknown_string_is_empty_not_a_crash():
    # The lookup logic itself must degrade gracefully (empty list, not a
    # KeyError or exception) for a state string that isn't even one of the
    # 21 known ones -- this is the scenario the database's CHECK constraint
    # prevents from ever being persisted (see test above), but the service
    # code's own lookup should still be robust independent of that.
    assert TransactionStateMachine.valid_events_from("TOTALLY_MADE_UP_STATE") == []
    assert ("TOTALLY_MADE_UP_STATE", "ANYTHING") not in TRANSITIONS


# ---------------------------------------------------------------------------
# 5. Audit log behavior
# ---------------------------------------------------------------------------


def test_rejected_transition_is_logged_as_REJECTED_TRANSITION(db_session, make_transaction):
    txn = make_transaction(state="CREATED")

    with pytest.raises(InvalidStateTransitionException):
        sm.transition(db_session, txn.id, "REFUNDED", created_by="test-user")

    log = db_session.execute(
        select(TransactionStateLog).where(TransactionStateLog.transaction_id == txn.id)
    ).scalar_one()
    assert log.event == "REJECTED_TRANSITION"
    assert log.from_state == "CREATED"
    assert log.to_state == "CREATED"  # unchanged, recorded as-is
    assert log.event_metadata["attempted_event"] == "REFUNDED"
    assert log.created_by == "test-user"


def test_successful_transition_records_gateway_reference_and_metadata(db_session, make_transaction):
    txn = make_transaction(state="ROUTE_SELECTED")

    sm.transition(
        db_session,
        txn.id,
        "AUTH_INITIATED",
        gateway_reference="pay_test_12345",
        gateway_response={"status": "pending"},
        metadata={"ip": "127.0.0.1"},
        created_by="test-user",
    )

    log = db_session.execute(
        select(TransactionStateLog).where(TransactionStateLog.transaction_id == txn.id)
    ).scalar_one()
    assert log.gateway_reference == "pay_test_12345"
    assert log.gateway_response == {"status": "pending"}
    assert log.event_metadata == {"ip": "127.0.0.1"}
    assert log.created_by == "test-user"


def test_audit_log_trigger_rejects_direct_update(db_session, make_transaction):
    # Independent of the state machine: directly prove the database trigger
    # (migrations/versions/6b8f3a667d11) actually blocks UPDATE on
    # transaction_state_log, which is what the state machine's correctness
    # ultimately relies on for immutability.
    txn = make_transaction(state="CREATED")
    sm.transition(db_session, txn.id, "ABANDONED", created_by="test")

    log = db_session.execute(
        select(TransactionStateLog).where(TransactionStateLog.transaction_id == txn.id)
    ).scalar_one()

    from sqlalchemy.exc import ProgrammingError

    with pytest.raises(ProgrammingError, match="append-only"):
        db_session.execute(
            TransactionStateLog.__table__.update()
            .where(TransactionStateLog.id == log.id)
            .values(event="TAMPERED")
        )
        db_session.flush()


# ---------------------------------------------------------------------------
# Additional tests added after the Phase 2 focused review
# ---------------------------------------------------------------------------


def test_transition_with_nonexistent_transaction_id_raises_clean_error(db_session):
    bogus_id = uuid.uuid4()  # a syntactically valid UUID that matches no row

    with pytest.raises(TransactionNotFoundError) as exc_info:
        sm.transition(db_session, bogus_id, "ROUTE_SELECTED", created_by="test")

    assert exc_info.value.transaction_id == bogus_id
    assert str(bogus_id) in str(exc_info.value)


def test_rejected_transition_with_no_gateway_data_still_logs_correctly(db_session, make_transaction):
    # gateway_reference / gateway_response / metadata all omitted (left as
    # their None defaults) -- the rejection path must not crash or silently
    # drop the REJECTED_TRANSITION record just because optional data is absent.
    txn = make_transaction(state="FAILED")

    with pytest.raises(InvalidStateTransitionException):
        sm.transition(db_session, txn.id, "CAPTURE_INITIATED")  # created_by left at its default too

    log = db_session.execute(
        select(TransactionStateLog).where(TransactionStateLog.transaction_id == txn.id)
    ).scalar_one()
    assert log.event == "REJECTED_TRANSITION"
    assert log.gateway_reference is None
    assert log.gateway_response is None
    assert log.event_metadata == {"attempted_event": "CAPTURE_INITIATED"}
    assert log.created_by == "system"  # the service's own default


def test_transition_updates_the_updated_at_timestamp(db_session, make_transaction):
    txn = make_transaction(state="CREATED")
    original_created_at = txn.created_at
    original_updated_at = txn.updated_at

    result = sm.transition(db_session, txn.id, "ROUTE_SELECTED", created_by="test")

    assert result.created_at == original_created_at  # created_at never changes
    assert result.updated_at > original_updated_at  # updated_at must advance


def test_sequential_transitions_on_the_same_session(db_session, make_transaction):
    # Two valid transitions applied one after another on the same session,
    # distinct from the true cross-connection concurrency test below --
    # this checks that the lock is cleanly released and reacquired, and
    # that version/state stay correct across repeated calls, without any
    # threading involved.
    txn = make_transaction(state="CREATED")

    first = sm.transition(db_session, txn.id, "ROUTE_SELECTED", created_by="test")
    assert first.state == "ROUTE_SELECTED"
    assert first.version == 2

    second = sm.transition(db_session, txn.id, "AUTH_INITIATED", created_by="test")
    assert second.state == "AUTH_INITIATED"
    assert second.version == 3

    logs = db_session.execute(
        select(TransactionStateLog)
        .where(TransactionStateLog.transaction_id == txn.id)
        .order_by(TransactionStateLog.created_at)
    ).scalars().all()
    assert [log.event for log in logs] == ["ROUTE_SELECTED", "AUTH_INITIATED"]
    assert [log.from_state for log in logs] == ["CREATED", "ROUTE_SELECTED"]
    assert [log.to_state for log in logs] == ["ROUTE_SELECTED", "AUTH_INITIATED"]


# ---------------------------------------------------------------------------
# KNOWN_STATES: distinguishing "unrecognised state" from "recognised but
# unwired/terminal state" in the exception, per the Phase 2 review
# ---------------------------------------------------------------------------


def test_exception_flags_a_genuinely_unrecognised_state():
    # This test deliberately does not touch the database at all: a state
    # value of "NOT_A_REAL_STATE" could never actually be persisted to a
    # transaction row (the CHECK constraint rejects it -- see
    # test_bogus_state_cannot_even_be_persisted above), so this exercises
    # the pure validation/message logic directly instead of faking a
    # scenario the database itself makes impossible.
    is_known = "NOT_A_REAL_STATE" in TransactionStateMachine.KNOWN_STATES
    assert is_known is False

    exc = InvalidStateTransitionException(
        transaction_id=uuid.uuid4(),
        from_state="NOT_A_REAL_STATE",
        attempted_event="ANYTHING",
        valid_events=[],
        is_known_state=is_known,
    )
    assert exc.is_known_state is False
    assert "not a recognised state in the documented state machine at all" in str(exc)


def test_exception_flags_a_recognised_but_unwired_state(db_session, make_transaction):
    # DISPUTE_OPENED is recognised (in KNOWN_STATES) but has no outgoing
    # transitions -- the message must say so, distinctly from "unrecognised".
    txn = make_transaction(state="DISPUTE_OPENED")

    with pytest.raises(InvalidStateTransitionException) as exc_info:
        sm.transition(db_session, txn.id, "ROUTE_SELECTED", created_by="test")

    assert exc_info.value.is_known_state is True
    assert "recognised state with no valid outgoing events" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 6. Concurrent transition attempts
#
# This test intentionally does NOT use the rollback-per-test fixtures above.
# Testing real row-level lock contention (SELECT ... FOR UPDATE blocking)
# requires two genuinely independent database connections that can each see
# the other's committed changes -- a single connection's SAVEPOINT can't
# simulate that.
#
# Consequence, disclosed explicitly: this test leaves ONE merchant, ONE
# transaction, and TWO transaction_state_log rows permanently in the
# database. They cannot be cleaned up even by this test itself, because the
# audit-log trigger (by design) rejects UPDATE/DELETE on
# transaction_state_log, and transactions can't be deleted while
# transaction_state_log rows still reference them via foreign key. This is
# the trigger working exactly as intended -- it doesn't make an exception
# for test data. All rows are clearly named so they're easy to identify.
# ---------------------------------------------------------------------------


def test_concurrent_transition_attempts_only_one_succeeds():
    setup_session = Session(bind=engine)
    try:
        m = Merchant(
            name="Phase 2 concurrency test merchant (PERMANENT - see test docstring)",
            api_key_hash="concurrency-test-" + uuid.uuid4().hex,
        )
        setup_session.add(m)
        setup_session.flush()

        txn = Transaction(
            merchant_id=m.id,
            merchant_order_id="phase2-concurrency-test-" + uuid.uuid4().hex,
            amount_paise=10000,
            currency="INR",
            state="AUTH_INITIATED",
        )
        setup_session.add(txn)
        setup_session.commit()
        transaction_id = txn.id
    finally:
        setup_session.close()

    results: dict[str, object] = {}
    barrier = threading.Barrier(2)

    def attempt(label: str):
        session = Session(bind=engine)
        try:
            barrier.wait(timeout=5)  # maximise the chance both race for the lock
            try:
                updated = sm.transition(session, transaction_id, "AUTHORISED", created_by=label)
                results[label] = ("success", updated.state)
            except InvalidStateTransitionException as exc:
                results[label] = ("rejected", exc.from_state)
        finally:
            session.close()

    t1 = threading.Thread(target=attempt, args=("thread-A",))
    t2 = threading.Thread(target=attempt, args=("thread-B",))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    outcomes = list(results.values())
    successes = [o for o in outcomes if o[0] == "success"]
    rejections = [o for o in outcomes if o[0] == "rejected"]

    # Exactly one thread must have won the race; the other must have been
    # cleanly rejected once it saw the already-updated state (AUTHORISED is
    # not a valid (state, event) key for a second "AUTHORISED" event).
    assert len(successes) == 1, f"expected exactly 1 success, got: {outcomes}"
    assert len(rejections) == 1, f"expected exactly 1 rejection, got: {outcomes}"

    verify_session = Session(bind=engine)
    try:
        final = verify_session.get(Transaction, transaction_id)
        assert final.state == "AUTHORISED"
        assert final.version == 2  # bumped exactly once, not twice

        logs = verify_session.execute(
            select(TransactionStateLog).where(TransactionStateLog.transaction_id == transaction_id)
        ).scalars().all()
        assert len(logs) == 2  # one success + one REJECTED_TRANSITION, no corruption
    finally:
        verify_session.close()


# ---------------------------------------------------------------------------
# 7. log_non_transition_event() -- Phase 3 audit-coverage addition
# ---------------------------------------------------------------------------


def test_log_non_transition_event_writes_a_row_with_unchanged_state(db_session, make_transaction):
    txn = make_transaction(state="AUTH_INITIATED")

    result = sm.log_non_transition_event(
        db_session,
        txn.id,
        "GATEWAY_OUTCOME_PENDING_OR_PROCESSING",
        gateway_reference=None,
        gateway_response={"category": "pending_or_processing", "raw_provider_status": "no_response_timeout"},
        metadata={"note": "simulated timeout"},
        created_by="test",
    )

    # The transaction itself is provably untouched.
    assert result.state == "AUTH_INITIATED"
    assert result.version == 1  # never bumped -- this is not a transition

    log = db_session.execute(
        select(TransactionStateLog).where(TransactionStateLog.transaction_id == txn.id)
    ).scalar_one()
    assert log.from_state == "AUTH_INITIATED"
    assert log.to_state == "AUTH_INITIATED"  # from_state == to_state, by construction
    assert log.event == "GATEWAY_OUTCOME_PENDING_OR_PROCESSING"
    assert log.gateway_response == {
        "category": "pending_or_processing",
        "raw_provider_status": "no_response_timeout",
    }
    assert log.event_metadata == {"note": "simulated timeout"}
    assert log.created_by == "test"


def test_log_non_transition_event_reads_current_state_fresh_not_from_caller(db_session, make_transaction):
    # Even if the caller's own in-memory view of the transaction were
    # stale, the logged from_state/to_state must reflect the transaction's
    # actual current DB state -- proven here by transitioning it first and
    # confirming the log reflects the state AFTER that transition.
    txn = make_transaction(state="CREATED")
    sm.transition(db_session, txn.id, "ROUTE_SELECTED", created_by="test")

    sm.log_non_transition_event(db_session, txn.id, "SOME_INFORMATIONAL_EVENT", created_by="test")

    logs = (
        db_session.execute(
            select(TransactionStateLog)
            .where(TransactionStateLog.transaction_id == txn.id)
            .order_by(TransactionStateLog.created_at)
        )
        .scalars()
        .all()
    )
    assert len(logs) == 2
    assert logs[1].event == "SOME_INFORMATIONAL_EVENT"
    assert logs[1].from_state == "ROUTE_SELECTED"
    assert logs[1].to_state == "ROUTE_SELECTED"


@pytest.mark.parametrize("reserved_event", sorted(_RESERVED_EVENT_NAMES)[:5] + ["REJECTED_TRANSITION"])
def test_log_non_transition_event_rejects_reserved_event_names(db_session, make_transaction, reserved_event):
    txn = make_transaction(state="CREATED")
    with pytest.raises(ValueError, match="reserved transition"):
        sm.log_non_transition_event(db_session, txn.id, reserved_event, created_by="test")

    # Nothing was written -- the rejection happens before any DB access.
    count = db_session.execute(
        select(TransactionStateLog).where(TransactionStateLog.transaction_id == txn.id)
    ).scalars().all()
    assert count == []


def test_log_non_transition_event_with_nonexistent_transaction_raises_clean_error(db_session):
    bogus_id = uuid.uuid4()
    with pytest.raises(TransactionNotFoundError) as exc_info:
        sm.log_non_transition_event(db_session, bogus_id, "SOME_EVENT", created_by="test")
    assert exc_info.value.transaction_id == bogus_id


def test_log_non_transition_event_rows_are_also_immutable(db_session, make_transaction):
    # Direct proof that the Phase 3 code path writes through the same
    # append-only table/trigger as transition() -- not a separate,
    # unprotected insert path.
    txn = make_transaction(state="CREATED")
    sm.log_non_transition_event(db_session, txn.id, "SOME_EVENT", created_by="test")

    log = db_session.execute(
        select(TransactionStateLog).where(TransactionStateLog.transaction_id == txn.id)
    ).scalar_one()

    from sqlalchemy.exc import ProgrammingError

    with pytest.raises(ProgrammingError, match="append-only"):
        db_session.execute(
            TransactionStateLog.__table__.update().where(TransactionStateLog.id == log.id).values(event="TAMPERED")
        )
        db_session.flush()


def test_log_non_transition_event_does_not_interfere_with_valid_events_from(db_session, make_transaction):
    # Calling the new method must not corrupt the pure (state, event) ->
    # state lookup used by transition()/valid_events_from() elsewhere.
    txn = make_transaction(state="AUTH_INITIATED")
    sm.log_non_transition_event(db_session, txn.id, "GATEWAY_OUTCOME_AMBIGUOUS_OR_UNKNOWN", created_by="test")

    assert TransactionStateMachine.valid_events_from("AUTH_INITIATED") == sorted(
        {event for (fs, event) in TRANSITIONS if fs == "AUTH_INITIATED"}
    )

    # A real transition still works correctly afterward.
    result = sm.transition(db_session, txn.id, "AUTHORISED", created_by="test")
    assert result.state == "AUTHORISED"
    assert result.version == 2
