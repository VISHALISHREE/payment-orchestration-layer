from __future__ import annotations

import uuid


class InvalidStateTransitionException(Exception):
    """Raised when an event is not a valid transition from a transaction's
    current state. Carries enough detail for the caller to understand both
    what was attempted and what would have been valid instead, per
    docs/state-machine.md Section 4.

    `is_known_state` distinguishes two different situations that would
    otherwise look identical (both have an empty `valid_events` list):
    - a *recognised* state (one of the 21 in docs/state-machine.md) that is
      simply terminal or not yet wired with any outgoing transitions
      (e.g. REFUNDED, or DISPUTE_OPENED), vs.
    - a state string that isn't recognised at all (shouldn't be reachable
      via the database's own CHECK constraint, but the service doesn't
      assume that and reports it distinctly regardless).
    """

    def __init__(
        self,
        transaction_id: uuid.UUID,
        from_state: str,
        attempted_event: str,
        valid_events: list[str],
        is_known_state: bool = True,
    ) -> None:
        self.transaction_id = transaction_id
        self.from_state = from_state
        self.attempted_event = attempted_event
        self.valid_events = valid_events
        self.is_known_state = is_known_state
        if not is_known_state:
            valid_desc = (
                f"'{from_state}' is not a recognised state in the documented "
                "state machine at all"
            )
        elif valid_events:
            valid_desc = "valid events from this state are: " + ", ".join(valid_events)
        else:
            valid_desc = (
                "this is a recognised state with no valid outgoing events "
                "(terminal, or not yet wired with any documented transitions)"
            )
        super().__init__(
            f"Transaction {transaction_id}: event '{attempted_event}' is not "
            f"valid from state '{from_state}'; {valid_desc}."
        )


class TransactionNotFoundError(Exception):
    """Raised when an operation references a transaction_id that does not
    exist, instead of leaking a raw SQLAlchemy NoResultFound to callers.
    """

    def __init__(self, transaction_id: uuid.UUID) -> None:
        self.transaction_id = transaction_id
        super().__init__(f"No transaction found with id {transaction_id}.")


class IdempotencyKeyConflictError(Exception):
    """Raised when an idempotency key is reused with request data that
    doesn't match what was stored the first time it was used (detected via
    request_hash mismatch). This is a client error -- the same key must
    always represent the same logical request. Never silently processed,
    and never returns the unrelated cached response for the earlier
    request under this key.
    """

    def __init__(self, merchant_id: uuid.UUID, key: str) -> None:
        self.merchant_id = merchant_id
        self.key = key
        super().__init__(
            f"Idempotency key '{key}' for merchant {merchant_id} was already "
            "used with different request data. The same key must always "
            "represent the same request."
        )


class AuthenticationError(Exception):
    """Raised when the Authorization header is missing, malformed, or does
    not match any merchant's api_key_hash. Maps to 401 via the handler in
    app/main.py, using the PDF Section A7.2 error envelope -- never
    FastAPI's default {"detail": ...} shape, so every error response in
    this project has one consistent shape regardless of where it's raised.
    """

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Authentication failed: {reason}")


class IdempotencyKeyInProgressError(Exception):
    """Raised when a request with this (merchant_id, key) is already being
    processed by another in-flight request (status still PROCESSING). The
    caller should treat this the way the PDF's own pseudocode does: as a
    409-style "try again shortly" condition, not a failure of either
    request.
    """

    def __init__(self, merchant_id: uuid.UUID, key: str) -> None:
        self.merchant_id = merchant_id
        self.key = key
        super().__init__(
            f"Idempotency key '{key}' for merchant {merchant_id} is already "
            "being processed by another request."
        )
