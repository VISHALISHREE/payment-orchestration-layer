"""Transaction state machine service.

Implements exactly the 27 documented transitions from docs/state-machine.md
(which in turn traces to Section A2 of the project PDF, plus failure
scenario FS-15 for rejected-transition logging and FS-08 for the
SETTLED -> REFUND_INITIATED path). No states or transitions beyond what is
documented are implemented — see docs/state-machine.md's "corrections"
note for the three fixes made to our own prior diagram before this code
was written (AUTH_TIMEOUT/ROUTE_FAILED are events not states; the missing
VOID_INITIATED -> VOIDED edge; the missing SETTLED -> REFUND_INITIATED edge).
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import InvalidStateTransitionException, TransactionNotFoundError
from app.models.transaction import Transaction
from app.models.transaction_state_log import TransactionStateLog

# (from_state, event) -> to_state
TRANSITIONS: dict[tuple[str, str], str] = {
    ("CREATED", "ROUTE_SELECTED"): "ROUTE_SELECTED",
    ("CREATED", "ABANDONED"): "ABANDONED",
    ("ROUTE_SELECTED", "AUTH_INITIATED"): "AUTH_INITIATED",
    ("ROUTE_SELECTED", "ROUTE_FAILED"): "FAILED",
    ("AUTH_INITIATED", "AUTHORISED"): "AUTHORISED",
    ("AUTH_INITIATED", "AUTH_FAILED"): "AUTH_FAILED",
    ("AUTH_INITIATED", "AUTH_TIMEOUT"): "AUTH_FAILED",
    ("AUTHORISED", "CAPTURE_INITIATED"): "CAPTURE_INITIATED",
    ("AUTHORISED", "VOID_INITIATED"): "VOID_INITIATED",
    ("AUTHORISED", "AUTH_EXPIRED"): "AUTH_EXPIRED",
    ("AUTH_FAILED", "ROUTE_SELECTED"): "ROUTE_SELECTED",
    ("AUTH_FAILED", "FAILED"): "FAILED",
    ("CAPTURE_INITIATED", "CAPTURED"): "CAPTURED",
    ("CAPTURE_INITIATED", "PARTIALLY_CAPTURED"): "PARTIALLY_CAPTURED",
    ("CAPTURE_INITIATED", "CAPTURE_FAILED"): "CAPTURE_FAILED",
    ("CAPTURE_FAILED", "CAPTURE_INITIATED"): "CAPTURE_INITIATED",
    ("CAPTURE_FAILED", "VOID_INITIATED"): "VOID_INITIATED",
    ("CAPTURED", "REFUND_INITIATED"): "REFUND_INITIATED",
    ("CAPTURED", "SETTLED"): "SETTLED",
    ("PARTIALLY_CAPTURED", "CAPTURE_INITIATED"): "CAPTURE_INITIATED",
    ("PARTIALLY_CAPTURED", "REFUND_INITIATED"): "REFUND_INITIATED",
    ("PARTIALLY_CAPTURED", "SETTLED"): "SETTLED",
    ("REFUND_INITIATED", "REFUNDED"): "REFUNDED",
    ("REFUND_INITIATED", "PARTIALLY_REFUNDED"): "PARTIALLY_REFUNDED",
    ("REFUND_INITIATED", "REFUND_FAILED"): "REFUND_FAILED",
    ("VOID_INITIATED", "VOIDED"): "VOIDED",
    ("SETTLED", "REFUND_INITIATED"): "REFUND_INITIATED",
}

# All 21 states recognised by the database CHECK constraint
# (migrations/versions/729c4f4a4d44_initial_schema.py). Used to distinguish
# a genuinely unknown state string from a known-but-terminal/unwired one.
KNOWN_STATES: frozenset[str] = frozenset(
    {
        "CREATED", "ROUTE_SELECTED", "AUTH_INITIATED", "AUTHORISED",
        "AUTH_FAILED", "CAPTURE_INITIATED", "CAPTURED", "PARTIALLY_CAPTURED",
        "CAPTURE_FAILED", "REFUND_INITIATED", "REFUNDED", "FAILED",
        "ABANDONED", "VOID_INITIATED", "VOIDED", "AUTH_EXPIRED", "SETTLED",
        "PARTIALLY_REFUNDED", "REFUND_FAILED", "DISPUTE_OPENED",
        "DISPUTE_RESOLVED",
    }
)


def _valid_events_from(state: str) -> list[str]:
    return sorted(event for (from_state, event) in TRANSITIONS if from_state == state)


# Event names reserved by the state machine itself -- a caller of
# log_non_transition_event() must not reuse one of these, so that reading
# the audit trail later can tell "a real transition happened" (event is one
# of these) apart from "nothing changed, this is informational" (event is
# anything else) without ambiguity.
_RESERVED_EVENT_NAMES: frozenset[str] = frozenset({event for (_, event) in TRANSITIONS}) | {
    "REJECTED_TRANSITION"
}


class TransactionStateMachine:
    """Validates and applies transaction state transitions.

    Locking strategy: SELECT ... FOR UPDATE on the transaction row for the
    duration of validate+apply+audit-log, per the pessimistic-locking
    pattern recommended in docs/architecture.md Section A8.1. This phase
    does not yet interleave a gateway API call inside the lock window (no
    gateway adapters exist yet) — that adaptation is explicitly future work,
    noted in docs/architecture.md.
    """

    TRANSITIONS = TRANSITIONS
    KNOWN_STATES = KNOWN_STATES

    @staticmethod
    def valid_events_from(state: str) -> list[str]:
        return _valid_events_from(state)

    def transition(
        self,
        session: Session,
        transaction_id: uuid.UUID,
        event: str,
        *,
        gateway_reference: str | None = None,
        gateway_response: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        created_by: str = "system",
        commit: bool = True,
    ) -> Transaction:
        """Attempt to apply `event` to the transaction identified by
        `transaction_id`. Returns the updated Transaction on success.

        Raises TransactionNotFoundError if transaction_id doesn't exist.
        Raises InvalidStateTransitionException on an invalid transition —
        the rejected attempt is still recorded in transaction_state_log
        before the exception is raised, per FS-15. A rejected transition
        always commits regardless of `commit`, since it's an error path,
        not part of any caller's batched-commit sequence.

        `commit=False` (see docs/performance-diagnosis-p95.md): lets a
        caller batch this transition into the SAME commit as other writes
        it's about to make in the same request -- e.g. two transitions
        that both must happen before a gateway call, or a final transition
        together with its circuit-breaker/idempotency bookkeeping. The row
        is still flushed (visible within the same session, FOR UPDATE lock
        still held until the caller's own commit/rollback), just not yet
        durably committed. ONLY use this when the caller's very next
        action, before returning a response, is another DB write destined
        for the same commit -- never leave a transition's commit() pending
        across anything that isn't already-queued DB work in this same
        request (an external call, a response being sent, etc. must never
        sit between a `commit=False` transition and the commit that
        actually persists it).
        """
        txn = session.execute(
            select(Transaction).where(Transaction.id == transaction_id).with_for_update()
        ).scalar_one_or_none()

        if txn is None:
            raise TransactionNotFoundError(transaction_id)

        from_state = txn.state
        key = (from_state, event)

        if key not in self.TRANSITIONS:
            rejection_log = TransactionStateLog(
                transaction_id=transaction_id,
                from_state=from_state,
                to_state=from_state,
                event="REJECTED_TRANSITION",
                gateway_reference=gateway_reference,
                gateway_response=gateway_response,
                event_metadata={**(metadata or {}), "attempted_event": event},
                created_by=created_by,
            )
            session.add(rejection_log)

            if commit:
                session.commit()
            else:
                session.flush()

            raise InvalidStateTransitionException(
                transaction_id=transaction_id,
                from_state=from_state,
                attempted_event=event,
                valid_events=self.valid_events_from(from_state),
                is_known_state=from_state in self.KNOWN_STATES,
            )

        to_state = self.TRANSITIONS[key]
        txn.state = to_state
        txn.version = txn.version + 1
        # updated_at is handled by the column's onupdate=func.now() (see
        # app/models/transaction.py) -- not set here, so it always comes
        # from the same clock as created_at's server_default.

        log = TransactionStateLog(
            transaction_id=transaction_id,
            from_state=from_state,
            to_state=to_state,
            event=event,
            gateway_reference=gateway_reference,
            gateway_response=gateway_response,
            event_metadata=metadata,
            created_by=created_by,
        )
        session.add(log)
        if commit:
            session.commit()
        else:
            session.flush()
        return txn

    def log_non_transition_event(
        self,
        session: Session,
        transaction_id: uuid.UUID,
        event: str,
        *,
        gateway_reference: str | None = None,
        gateway_response: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        created_by: str = "system",
    ) -> Transaction:
        """Record an event that does NOT change the transaction's state --
        e.g. a gateway call that returned a pending/ambiguous/unrecognized
        outcome (docs/payment-outcome-design-proposal.md Sections 1.3-1.5).
        Those outcomes must never fire a state transition (doing so would
        risk the exact "treat an unknown outcome as a confirmed one"
        mistake this whole project exists to prevent), but leaving them
        completely unlogged was a real audit-coverage gap: before this
        method, there was no way to record "we called the gateway and
        learned nothing confirmed" at all.

        Writes a transaction_state_log row with from_state == to_state ==
        the transaction's CURRENT state, read fresh under the same
        SELECT ... FOR UPDATE lock transition() uses -- never supplied by
        the caller -- so the row always accurately reflects reality even
        if the caller's own view of the state is stale. Does NOT touch
        TRANSITIONS, does NOT change txn.state or txn.version, and is not
        a bypass of transition validation: nothing about the transaction
        changes except that one more row now exists in its audit trail.

        `event` must not collide with a real transition event name or the
        reserved "REJECTED_TRANSITION" sentinel -- raises ValueError if it
        does, so that reading the audit trail later can tell "a real
        transition happened" apart from "purely informational" without
        ambiguity.

        Raises TransactionNotFoundError if transaction_id doesn't exist.
        """
        if event in _RESERVED_EVENT_NAMES:
            raise ValueError(
                f"'{event}' is a reserved transition/rejection event name; "
                "log_non_transition_event() is only for events that are "
                "not state transitions. Use transition() instead."
            )

        txn = session.execute(
            select(Transaction).where(Transaction.id == transaction_id).with_for_update()
        ).scalar_one_or_none()
        if txn is None:
            raise TransactionNotFoundError(transaction_id)

        log = TransactionStateLog(
            transaction_id=transaction_id,
            from_state=txn.state,
            to_state=txn.state,
            event=event,
            gateway_reference=gateway_reference,
            gateway_response=gateway_response,
            event_metadata=metadata,
            created_by=created_by,
        )
        session.add(log)
        session.commit()
        return txn
