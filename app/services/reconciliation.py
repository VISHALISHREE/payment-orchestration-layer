"""Reconciliation engine -- PDF Section A5.5.

Two distinct checks, because they answer two different questions and have
different safety implications:

1. `run()` -- stale-pending resolution. Finds transactions stuck in a
   PENDING-style state (AUTH_INITIATED/CAPTURE_INITIATED/VOID_INITIATED/
   REFUND_INITIATED) longer than expected, calls the adapter's
   check_status(), and either resolves them (CONFIRMED_SUCCESS/
   CONFIRMED_FAILURE -> apply the matching state transition) or escalates
   them (anything else -> log to reconciliation_log, transaction state
   left exactly where it was). Reaching this point because a deadline
   elapsed is NEVER treated as proof of failure -- escalation, not a
   verdict, per the project's own non-negotiable safety rules.

2. `verify_settlement()` -- FS-11's specific scenario: an ALREADY-CAPTURED
   transaction whose gateway status is re-checked and found to actually
   be failed/reversed. This is a CRITICAL ANOMALY (discrepancy_type=
   SETTLEMENT_MISMATCH), logged for human review -- per the PDF's own FS-11
   requirement, this NEVER auto-triggers a refund or changes the
   transaction's state (CAPTURED has no transition for "actually it
   failed" -- VOID/REFUND are deliberate human actions, not automatic
   consequences of a reconciliation finding).

Concurrency safety ("ensure concurrent workers cannot cause duplicate
processing"): stale transactions are selected with
`SELECT ... FOR UPDATE SKIP LOCKED`, the standard Postgres pattern for
multiple workers pulling from the same queue -- two concurrent runs each
get a disjoint set of rows to process, never the same one twice.

Recovery across restarts: every transaction is examined and resolved (or
logged) independently, each inside its own lock-check-commit cycle (same
pattern as every other service in this project). A crash mid-run simply
means the next run rediscovers whatever is still stale and picks up
where the database's own state left off -- no separate "resume" state is
needed because nothing but the database is ever the source of truth.

This module provides the reconciliation LOGIC as a plain service,
runnable from a test, a script, or (future) a scheduler -- it does not
itself start a background scheduler/cron loop. Per the task's own
instruction not to pretend an unimplemented background service already
exists: there is no actual periodic scheduler wired up anywhere in this
project; `POST /api/v1/reconciliation/trigger` (app/api/reconciliation.py)
is the only way a run currently starts, and it must be called explicitly.
"""

from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.gateways import MOCK_ADAPTERS, OutcomeCategory
from app.gateways.base import MockControl
from app.models.reconciliation_log import ReconciliationLog
from app.models.transaction import Transaction
from app.services.state_machine import TransactionStateMachine

# PENDING-style state -> the event to fire on CONFIRMED_SUCCESS /
# CONFIRMED_FAILURE respectively. None means "no matching transition
# exists" (VOID_INITIATED/REFUND_INITIATED have no _FAILED equivalent) --
# those cases are logged via log_non_transition_event instead.
_STALE_STATE_RESOLUTION: dict[str, tuple[str, str | None]] = {
    "AUTH_INITIATED": ("AUTHORISED", "AUTH_FAILED"),
    "CAPTURE_INITIATED": ("CAPTURED", "CAPTURE_FAILED"),
    "VOID_INITIATED": ("VOIDED", None),
    "REFUND_INITIATED": ("REFUNDED", None),
}

_DEFAULT_STALE_AFTER = datetime.timedelta(minutes=5)


@dataclass
class ReconciliationRunResult:
    run_id: uuid.UUID
    examined: int = 0
    resolved: int = 0
    escalated: int = 0
    anomalies: int = 0
    transaction_ids: list[uuid.UUID] = field(default_factory=list)


class ReconciliationEngine:
    def __init__(self, state_machine: TransactionStateMachine | None = None):
        self._state_machine = state_machine or TransactionStateMachine()

    def _adapter_for(self, gateway: str | None):
        if not gateway or gateway not in MOCK_ADAPTERS:
            return None
        return MOCK_ADAPTERS[gateway]()

    def find_stale_transaction_ids(
        self, session: Session, stale_after: datetime.timedelta = _DEFAULT_STALE_AFTER, limit: int = 100
    ) -> list[uuid.UUID]:
        """IDs only, unlocked -- just a candidate list. Each ID is
        re-fetched and re-locked individually in `run()` (one
        SELECT...FOR UPDATE SKIP LOCKED per row, re-validated for
        staleness at that point), never locked here as a batch. Locking
        many rows in one query and then processing them in a loop would
        be unsafe: each row's own transition()/log_non_transition_event()
        call commits internally (see their own docstrings), which would
        release EVERY lock in the batch at the first commit, not just the
        current row's -- defeating the "no duplicate processing" guarantee
        for every row after the first. One row locked, processed, and
        committed at a time is the correct, standard pattern for a
        SKIP LOCKED work queue with multiple workers.
        """
        cutoff = datetime.datetime.now(datetime.timezone.utc) - stale_after
        return list(
            session.execute(
                select(Transaction.id)
                .where(
                    Transaction.state.in_(list(_STALE_STATE_RESOLUTION.keys())),
                    Transaction.updated_at < cutoff,
                )
                .order_by(Transaction.updated_at)
                .limit(limit)
            )
            .scalars()
            .all()
        )

    def _lock_if_still_stale(
        self, session: Session, transaction_id: uuid.UUID, stale_after: datetime.timedelta
    ) -> Transaction | None:
        cutoff = datetime.datetime.now(datetime.timezone.utc) - stale_after
        return session.execute(
            select(Transaction)
            .where(
                Transaction.id == transaction_id,
                Transaction.state.in_(list(_STALE_STATE_RESOLUTION.keys())),
                Transaction.updated_at < cutoff,
            )
            .with_for_update(skip_locked=True)
        ).scalar_one_or_none()

    def run(
        self,
        session: Session,
        mock_overrides: dict[uuid.UUID, MockControl] | None = None,
        default_mock: MockControl = MockControl(response="success"),
        stale_after: datetime.timedelta = _DEFAULT_STALE_AFTER,
        run_id: uuid.UUID | None = None,
    ) -> ReconciliationRunResult:
        run_id = run_id or uuid.uuid4()
        mock_overrides = mock_overrides or {}
        result = ReconciliationRunResult(run_id=run_id)

        candidate_ids = self.find_stale_transaction_ids(session, stale_after=stale_after)
        for candidate_id in candidate_ids:
            txn = self._lock_if_still_stale(session, candidate_id, stale_after)
            if txn is None:
                # Already claimed by another worker (lock held elsewhere)
                # or already resolved since the candidate list was built.
                continue

            result.examined += 1
            result.transaction_ids.append(txn.id)
            # Captured BEFORE any transition() call, which mutates this
            # same in-memory object's .state in place -- see _log()'s
            # docstring for why this must not be read from txn after.
            original_state = txn.state

            adapter = self._adapter_for(txn.gateway)
            if adapter is None:
                self._log(session, run_id, txn.id, original_state, None, "NO_ADAPTER_AVAILABLE", "escalated_no_adapter")
                result.escalated += 1
                continue

            mock = mock_overrides.get(txn.id, default_mock)
            status = adapter.check_status(txn.gateway_reference, txn.merchant_order_id, mock)
            success_event, failure_event = _STALE_STATE_RESOLUTION[original_state]

            if status.category == OutcomeCategory.CONFIRMED_SUCCESS:
                self._state_machine.transition(
                    session, txn.id, success_event,
                    gateway_reference=status.gateway_reference or txn.gateway_reference,
                    gateway_response={"source": "reconciliation", "raw_provider_status": status.raw_provider_status},
                    created_by="reconciliation",
                )
                self._log(session, run_id, txn.id, original_state, status.category.value, None, "resolved_success")
                result.resolved += 1
            elif status.category == OutcomeCategory.CONFIRMED_FAILURE:
                if failure_event is not None:
                    self._state_machine.transition(
                        session, txn.id, failure_event,
                        gateway_reference=status.gateway_reference or txn.gateway_reference,
                        gateway_response={"source": "reconciliation", "raw_provider_status": status.raw_provider_status},
                        created_by="reconciliation",
                    )
                else:
                    self._state_machine.log_non_transition_event(
                        session, txn.id, "RECONCILIATION_CONFIRMED_FAILURE_NO_TRANSITION",
                        gateway_reference=status.gateway_reference,
                        gateway_response={"source": "reconciliation", "raw_provider_status": status.raw_provider_status},
                        created_by="reconciliation",
                    )
                self._log(session, run_id, txn.id, original_state, status.category.value, None, "resolved_failure")
                result.resolved += 1
            else:
                # PENDING/AMBIGUOUS/UNRECOGNIZED: still don't know. Escalate,
                # never treat the elapsed deadline as proof of failure.
                self._state_machine.log_non_transition_event(
                    session, txn.id, f"RECONCILIATION_STILL_{status.category.value.upper()}",
                    gateway_reference=status.gateway_reference,
                    gateway_response={"source": "reconciliation", "raw_provider_status": status.raw_provider_status},
                    created_by="reconciliation",
                )
                self._log(
                    session, run_id, txn.id, original_state, status.category.value,
                    "STILL_UNRESOLVED", "escalated_for_manual_review",
                )
                result.escalated += 1

        return result

    def verify_settlement(
        self,
        session: Session,
        transaction_ids: list[uuid.UUID],
        mock_overrides: dict[uuid.UUID, MockControl] | None = None,
        default_mock: MockControl = MockControl(response="success"),
        run_id: uuid.UUID | None = None,
    ) -> ReconciliationRunResult:
        """FS-11: re-verify already-CAPTURED transactions against the
        gateway. A confirmed mismatch (gateway says failed/reversed) is a
        CRITICAL ANOMALY -- logged, never auto-resolved. See module
        docstring.
        """
        run_id = run_id or uuid.uuid4()
        mock_overrides = mock_overrides or {}
        result = ReconciliationRunResult(run_id=run_id)

        for txn_id in transaction_ids:
            # Explicit SELECT...FOR UPDATE SKIP LOCKED (not Session.get()'s
            # with_for_update=True, which does not reliably pass through
            # skip_locked) -- same concurrency-safety requirement as run():
            # a row already claimed by another worker is skipped, not
            # waited on.
            txn = session.execute(
                select(Transaction).where(Transaction.id == txn_id).with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if txn is None or txn.state != "CAPTURED":
                continue
            result.examined += 1
            result.transaction_ids.append(txn.id)

            adapter = self._adapter_for(txn.gateway)
            if adapter is None:
                self._log(session, run_id, txn.id, "CAPTURED", None, "NO_ADAPTER_AVAILABLE", "escalated_no_adapter")
                result.escalated += 1
                continue

            mock = mock_overrides.get(txn.id, default_mock)
            status = adapter.check_status(txn.gateway_reference, txn.merchant_order_id, mock)

            if status.category == OutcomeCategory.CONFIRMED_FAILURE:
                # The critical anomaly: internally CAPTURED, gateway now
                # confirms it failed/reversed. Log only -- no state
                # change, no automatic refund, per FS-11 verbatim.
                self._log(
                    session, run_id, txn.id, "CAPTURED", status.category.value,
                    "SETTLEMENT_MISMATCH_CAPTURED_BUT_GATEWAY_FAILED", "flagged_for_human_review",
                )
                result.anomalies += 1
            elif status.category == OutcomeCategory.CONFIRMED_SUCCESS:
                self._log(session, run_id, txn.id, "CAPTURED", status.category.value, None, "confirmed_matches")
                result.resolved += 1
            else:
                self._log(
                    session, run_id, txn.id, "CAPTURED", status.category.value,
                    "INCONCLUSIVE", "inconclusive_recheck_later",
                )
                result.escalated += 1

        return result

    def _log(
        self,
        session: Session,
        run_id: uuid.UUID,
        transaction_id: uuid.UUID,
        internal_state: str,
        gateway_state: str | None,
        discrepancy_type: str | None,
        resolution: str,
    ) -> None:
        """`internal_state` must be the state as it was WHEN RECONCILIATION
        FOUND it (captured by the caller before any transition()/
        log_non_transition_event() call), never read from `txn.state`
        here -- transition() mutates the same in-memory object in place,
        so reading txn.state after calling it would record the NEW state
        reconciliation just applied, not what it found and is reporting
        on. Found and fixed via testing.
        """
        session.add(
            ReconciliationLog(
                run_id=run_id,
                transaction_id=transaction_id,
                internal_state=internal_state,
                gateway_state=gateway_state,
                discrepancy_type=discrepancy_type,
                resolution=resolution,
            )
        )
        session.commit()
