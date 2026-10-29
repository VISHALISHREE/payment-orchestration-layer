"""Database operations for webhook queue processing and retries."""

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


def claim_next_webhook(db: Session) -> WebhookQueue | None:
    """Claim one eligible webhook without competing with other workers."""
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
        db.commit()
        db.refresh(item)

        return item

    except Exception:
        db.rollback()
        raise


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

