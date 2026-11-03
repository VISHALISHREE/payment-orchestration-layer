"""Database operations for webhook queue processing and retries.

Crash recovery (lease/timeout mechanism): see `reap_abandoned_webhooks()`
and its module-level docstring below for the full design. Summary: no
schema change was needed or made -- `next_retry_at` is reused for a
SECOND meaning, conditional on `status`. When `status == 'FAILED'`, it
means what it always has ("next eligible retry time"). When
`status == 'PROCESSING'`, it means "this processing lease expires at" --
set by `claim_next_webhook()` the moment a row is claimed. A row is only
ever in one status at a time, so this is never ambiguous, just
non-obvious from the column name alone -- hence this note.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.exceptions import InvalidStateTransitionException
from app.core.redaction import redact_gateway_response
from app.models.processed_webhook_event import ProcessedWebhookEvent
from app.models.transaction import Transaction
from app.models.webhook_queue import WebhookQueue
from app.services.state_machine import TransactionStateMachine


CLAIMABLE_STATUSES = ("PENDING", "FAILED")

# How long a worker has to finish processing a claimed item before it's
# considered abandoned and eligible for another worker to reclaim (via
# reap_abandoned_webhooks(), below). Chosen against this project's own
# measured processing time, not guessed: even under the heaviest real
# load tested (docs/performance-diagnosis-p95.md's 100-VU k6 benchmark),
# individual DB operations completed in well under a second, and
# process_claimed_webhook() does FEWER operations than a payment-creation
# request. 120 seconds is a wide margin above any realistic processing
# duration -- long enough that a merely slow (not crashed) worker is
# never at real risk of its lease nominally "expiring" while genuinely
# still working (and even if the clock-based lease did lapse during truly
# slow processing, the row-lock check in reap_abandoned_webhooks still
# prevents it from ever being stolen -- see that function's docstring),
# while short enough that a genuinely crashed worker's abandoned item
# doesn't sit unrecovered for an unreasonable time. Configurable here if
# a different environment's realistic processing time changes.
LEASE_DURATION_SECONDS = 120


def claim_next_webhook(db: Session) -> WebhookQueue | None:
    """Claim one eligible webhook without competing with other workers.

    Sets a processing LEASE (`next_retry_at = now + LEASE_DURATION_SECONDS`)
    at the same time as marking the row PROCESSING -- see
    reap_abandoned_webhooks() for how this lease is used to recover a row
    abandoned by a crashed worker, and the module docstring for why this
    doesn't require a schema change.
    """
    now = datetime.now(timezone.utc)

    statement = (
        select(WebhookQueue)
        .where(
            WebhookQueue.status.in_(CLAIMABLE_STATUSES),
            WebhookQueue.retry_count < WebhookQueue.max_retries,
            or_(
                WebhookQueue.next_retry_at.is_(None),
                WebhookQueue.next_retry_at <= now,
            ),
        )
        .order_by(WebhookQueue.created_at, WebhookQueue.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )

    try:
        item = db.execute(statement).scalar_one_or_none()

        if item is None:
            db.rollback()
            return None

        item.status = "PROCESSING"
        item.next_retry_at = now + timedelta(seconds=LEASE_DURATION_SECONDS)
        db.commit()
        db.refresh(item)

        return item

    except Exception:
        db.rollback()
        raise


def reap_abandoned_webhooks(db: Session) -> bool:
    """Recover ONE webhook_queue row abandoned by a crashed worker.

    A row is eligible if `status == 'PROCESSING'` AND its lease has
    lapsed -- `next_retry_at <= now()`, OR `next_retry_at IS NULL`
    (a row claimed by a pre-this-feature worker, which never set a
    lease at all; treating "no lease recorded" as immediately eligible
    makes any such legacy stuck row self-heal on the very first reap
    pass after this code is deployed, with no manual data fix needed).

    Safety: uses the EXACT same `SELECT ... FOR UPDATE SKIP LOCKED`
    pattern as claim_next_webhook(). This is what actually makes it safe
    to never steal a row still being worked on by a LIVE worker,
    regardless of what the lease timestamp says: process_claimed_webhook()
    holds its own `FOR UPDATE` lock on the row for the ENTIRE duration of
    real processing (from its initial SELECT to its own final commit) --
    a worker that is merely slow (GC pause, a slow query), not crashed,
    is still holding that lock, so this function's own
    `FOR UPDATE SKIP LOCKED` simply skips the row entirely and returns
    False for it, no matter how long the clock-based lease has
    technically been expired. This function can only ever successfully
    acquire a row whose claiming transaction has GENUINELY ended --
    either committed (in which case `status` is no longer 'PROCESSING',
    so the WHERE clause already excludes it) or aborted/disconnected
    (a real crash, which is exactly what this exists to recover from).

    Recovery itself is NOT a new code path: once a row is locked, this
    calls the EXISTING mark_webhook_failed() -- the same function a
    normal processing failure uses -- so retry_count incrementing,
    exponential backoff, and DLQ-on-exhaustion are all exactly the
    existing, already-tested behavior, applied uniformly to "processing
    failed because the worker crashed" the same way as any other
    failure. retry_count is incremented EXACTLY ONCE per reaped row,
    by that one mark_webhook_failed() call -- this function does not
    touch retry_count itself.

    What happens to the crashed worker's old in-memory reference to this
    item, if it somehow comes back (e.g. a long GC pause, not a real
    crash): see process_claimed_webhook()'s and mark_webhook_completed()'s
    own `WHERE status == 'PROCESSING'` guards -- both already return a
    clean "not found" result instead of acting, once this function has
    changed the row's status away from PROCESSING. No code change was
    needed there; those guards already existed and already provide this
    protection.

    Returns True if a row was reaped, False if there was nothing
    eligible right now.
    """
    now = datetime.now(timezone.utc)

    statement = (
        select(WebhookQueue)
        .where(
            WebhookQueue.status == "PROCESSING",
            or_(
                WebhookQueue.next_retry_at.is_(None),
                WebhookQueue.next_retry_at <= now,
            ),
        )
        .order_by(WebhookQueue.created_at, WebhookQueue.id)
        .with_for_update(skip_locked=True)
        .limit(1)
    )

    try:
        item = db.execute(statement).scalar_one_or_none()

        if item is None:
            db.rollback()
            return False

        webhook_id = item.id
    except Exception:
        db.rollback()
        raise

    mark_webhook_failed(
        db, webhook_id, "Abandoned: processing lease expired (worker likely crashed)."
    )
    return True


def mark_webhook_completed(db: Session, webhook_id: int) -> bool:
    """Mark a successfully processed webhook as completed."""
    try:
        statement = (
            select(WebhookQueue)
            .where(
                WebhookQueue.id == webhook_id,
                WebhookQueue.status == "PROCESSING",
            )
            .with_for_update()
        )

        item = db.execute(statement).scalar_one_or_none()

        if item is None:
            db.rollback()
            return False

        item.status = "COMPLETED"
        item.processed_at = datetime.now(timezone.utc)
        item.next_retry_at = None
        item.error_message = None

        db.commit()
        return True

    except Exception:
        db.rollback()
        raise


def mark_webhook_failed(
    db: Session,
    webhook_id: int,
    error_message: str,
) -> str:
    """Schedule a retry or move an exhausted webhook into the DLQ.

    Retry delays use exponential backoff: 2, 4, 8, ... seconds,
    capped at five minutes.
    """
    try:
        statement = (
            select(WebhookQueue)
            .where(
                WebhookQueue.id == webhook_id,
                WebhookQueue.status == "PROCESSING",
            )
            .with_for_update()
        )

        item = db.execute(statement).scalar_one_or_none()

        if item is None:
            db.rollback()
            return "NOT_FOUND_OR_NOT_PROCESSING"

        item.retry_count += 1
        item.error_message = error_message[:2000]
        item.processed_at = None

        if item.retry_count >= item.max_retries:
            item.status = "DLQ"
            item.next_retry_at = None
        else:
            item.status = "FAILED"
            delay_seconds = min(2 ** (item.retry_count), 300)
            item.next_retry_at = datetime.now(timezone.utc) + timedelta(
                seconds=delay_seconds
            )

        result = item.status
        db.commit()
        return result

    except Exception:
        db.rollback()
        raise

EVENT_TYPE_TO_STATE_EVENT = {
    "payment.authorized": "AUTHORISED",
    "payment.captured": "CAPTURED",
    "payment.failed": "AUTH_FAILED",
    "payment.refunded": "REFUNDED",
}

_state_machine = TransactionStateMachine()


def process_claimed_webhook(db: Session, webhook_id: int) -> str:
    """Process one previously claimed, signature-verified webhook.

    The webhook must already have passed signature and payload validation
    before it was placed in the queue.
    """
    try:
        item = db.execute(
            select(WebhookQueue)
            .where(
                WebhookQueue.id == webhook_id,
                WebhookQueue.status == "PROCESSING",
            )
            .with_for_update()
        ).scalar_one_or_none()

        if item is None:
            db.rollback()
            return "NOT_FOUND_OR_NOT_PROCESSING"

        gateway = item.gateway
        payload = item.payload

        # Reject malformed queued payloads without changing payment state.
        required_fields = {
            "event_id",
            "event_type",
            "gateway_reference",
            "amount_paise",
        }
        if not isinstance(payload, dict) or not required_fields.issubset(payload):
            item.retry_count = item.max_retries
            item.status = "DLQ"
            item.error_message = "Queued webhook has an invalid payload."
            item.next_retry_at = None
            db.commit()
            return "DLQ"

        txn = db.execute(
            select(Transaction)
            .where(
                Transaction.gateway == gateway,
                Transaction.gateway_reference == payload["gateway_reference"],
           )
           .with_for_update()
        ).scalar_one_or_none()

        if txn is None:
            # Keep unresolved events available for later investigation.
            item.status = "FAILED"
            item.retry_count += 1
            item.error_message = "No matching transaction found."
            item.next_retry_at = (
                datetime.now(timezone.utc)
                + timedelta(seconds=min(2 ** item.retry_count, 300))
            )

            if item.retry_count >= item.max_retries:
                item.status = "DLQ"
                item.next_retry_at = None

            db.commit()
            return item.status

        amount = payload["amount_paise"]
        currency = payload.get("currency", "INR")

        if (
            isinstance(amount, bool)
            or not isinstance(amount, int)
            or amount != txn.amount_paise
            or currency != txn.currency
        ):
            item.status = "DLQ"
            item.error_message = "Webhook amount or currency mismatch."
            item.next_retry_at = None
            db.commit()
            return "DLQ"

        payload_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

        dedup_insert = (
            pg_insert(ProcessedWebhookEvent)
            .values(
                event_id=str(payload["event_id"]),
                gateway=gateway,
                event_type=str(payload["event_type"]),
                payload_hash=payload_hash,
                transaction_id=txn.id,
            )
            .on_conflict_do_nothing(
                index_elements=["gateway", "event_id"]
            )
            .returning(ProcessedWebhookEvent.event_id)
        )

        inserted = db.execute(dedup_insert).first()

        if inserted is None:
            item.status = "COMPLETED"
            item.processed_at = datetime.now(timezone.utc)
            item.next_retry_at = None
            item.error_message = None
            db.commit()
            return "COMPLETED_DUPLICATE"

        event = EVENT_TYPE_TO_STATE_EVENT.get(payload["event_type"])

        if event is not None:
            try:
                _state_machine.transition(
                    db,
                    txn.id,
                    event,
                    gateway_reference=payload["gateway_reference"],
                    gateway_response=redact_gateway_response({
                        "source": "webhook_queue",
                        "gateway": gateway,
                        "event_type": payload["event_type"],
                    }),
                    created_by=f"webhook:{gateway}",
                    commit=False,
                )
            except InvalidStateTransitionException:
                # The state machine records and commits rejected transitions.
                # The event is acknowledged as a benign no-op.
                pass

        item.status = "COMPLETED"
        item.processed_at = datetime.now(timezone.utc)
        item.next_retry_at = None
        item.error_message = None

        db.commit()
        return "COMPLETED"

    except Exception:
        db.rollback()
        raise

