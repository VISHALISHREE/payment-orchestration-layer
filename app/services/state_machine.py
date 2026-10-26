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
    ) -> Transaction:
        """Attempt to apply `event` to the transaction identified by
        `transaction_id`. Returns the updated Transaction on success.

        Raises TransactionNotFoundError if transaction_id doesn't exist.
        Raises InvalidStateTransitionException on an invalid transition —
        the rejected attempt is still recorded in transaction_state_log
        before the exception is raised, per FS-15.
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
            session.commit()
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
        session.commit()
        return txn
