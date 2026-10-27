"""POST /api/v1/webhooks/{razorpay,stripe,payu,upi} -- PDF Section A5.

Pipeline (PDF Section A5.2), implemented synchronously (no webhook_queue/
DLQ in this task -- see docs for that scope note):

  raw body bytes -> signature verification -> parse + validate payload
  -> look up the transaction by gateway_reference -> deduplication
  (atomic insert into processed_webhook_events, WITH transaction_id
  already resolved, since that table is append-only -- no UPDATE is ever
  possible to backfill it later, per migration 6b8f3a667d11) -> amount/
  currency cross-check (the direct fix for this project's own C4 "Webhook
  Replay Fraud" case study) -> map event_type to a state machine event ->
  apply the transition, tolerating an already-resolved/out-of-order
  transaction gracefully (FS-02 duplicate delivery, FS-06 webhook
  before/after the synchronous API response).

Safety invariants carried over from the payments API:
- Signature verification ALWAYS happens first, against the raw body
  bytes, before any parsing or processing -- an attacker who can't
  produce a valid signature never reaches application logic at all.
- A transition is only ever attempted for an event_type this project
  explicitly recognizes; anything else is acknowledged (200, so the
  gateway stops retrying) without ever touching application state.
- An InvalidStateTransitionException (duplicate/out-of-order webhook
  after the transaction already resolved another way) is caught and
  acknowledged as a benign no-op -- the state machine's own built-in
  REJECTED_TRANSITION logging already recorded the attempt; this is not
  swallowing an error, it's declining to treat "already handled" as a
  failure.
"""

from __future__ import annotations

import hashlib
import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.config import WEBHOOK_SECRETS
from app.core.errors import error_response
from app.core.exceptions import InvalidStateTransitionException
from app.core.redaction import redact_gateway_response
from app.db.session import get_db
from app.models.processed_webhook_event import ProcessedWebhookEvent
from app.models.transaction import Transaction
from app.schemas.webhook import WebhookPayload
from app.services.state_machine import TransactionStateMachine
from app.webhooks.signatures import verify_payu, verify_razorpay, verify_stripe, verify_upi

router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])

state_machine = TransactionStateMachine()

# event_type -> state machine event. Anything not listed here is
# acknowledged without any transition attempt (see module docstring).
EVENT_TYPE_TO_STATE_EVENT: dict[str, str] = {
    "payment.authorized": "AUTHORISED",
    "payment.captured": "CAPTURED",
    "payment.failed": "AUTH_FAILED",
    "payment.refunded": "REFUNDED",
}

_VALID_GATEWAYS = ("razorpay", "stripe", "payu", "upi")


def _verify_signature(gateway: str, raw_body: bytes, payload_dict: dict, headers) -> bool:
    secret = WEBHOOK_SECRETS[gateway]
    if gateway == "razorpay":
        return verify_razorpay(raw_body, headers.get("X-Razorpay-Signature", ""), secret)
    if gateway == "stripe":
        return verify_stripe(raw_body, headers.get("Stripe-Signature", ""), secret)
    if gateway == "upi":
        return verify_upi(raw_body, headers.get("X-UPI-Signature", ""), secret)
    # payu
    fields = "|".join(
        str(payload_dict.get(k, "")) for k in ("event_id", "gateway_reference", "amount_paise", "event_type")
    )
    return verify_payu(fields, headers.get("X-PayU-Signature", ""), secret)


async def _handle_webhook(gateway: str, request: Request, db: Session) -> JSONResponse:
    raw_body = await request.body()

    try:
        payload_dict = json.loads(raw_body)
    except json.JSONDecodeError:
        return error_response(400, "INVALID_WEBHOOK_PAYLOAD", "Request body is not valid JSON.")

    # Signature verification happens FIRST, against the raw bytes, before
    # any further processing -- see module docstring.
    if not _verify_signature(gateway, raw_body, payload_dict, request.headers):
        return error_response(401, "INVALID_WEBHOOK_SIGNATURE", "Webhook signature verification failed.")

    try:
        payload = WebhookPayload.model_validate(payload_dict)
    except Exception:
        return error_response(422, "INVALID_WEBHOOK_PAYLOAD", "Webhook payload failed schema validation.")

    txn = db.execute(
        select(Transaction).where(Transaction.gateway_reference == payload.gateway_reference)
    ).scalar_one_or_none()

    # Deduplication: atomic, with transaction_id already resolved (the
    # table is append-only -- see module docstring for why this can't be
    # backfilled later via UPDATE).
    payload_hash = hashlib.sha256(raw_body).hexdigest()
    insert_stmt = (
        pg_insert(ProcessedWebhookEvent)
        .values(
            event_id=payload.event_id,
            gateway=gateway,
            event_type=payload.event_type,
            payload_hash=payload_hash,
            transaction_id=txn.id if txn else None,
        )
        .on_conflict_do_nothing(index_elements=["gateway", "event_id"])
        .returning(ProcessedWebhookEvent.event_id)
    )
    won_insert = db.execute(insert_stmt).first() is not None
    db.commit()
    if not won_insert:
        # Already processed -- acknowledge, do NOT reprocess (PDF A5.4).
        return JSONResponse(status_code=200, content={"status": "duplicate_ignored"})

    if txn is None:
        return JSONResponse(status_code=200, content={"status": "acknowledged_no_matching_transaction"})

    # Amount/currency cross-check -- the direct fix for this project's own
    # C4 "Webhook Replay Fraud" case study (a validly-signed webhook for a
    # DIFFERENT, smaller payment must not be trusted to confirm THIS
    # transaction just because the signature itself checks out).
    if payload.amount_paise != txn.amount_paise or payload.currency != txn.currency:
        return error_response(
            401, "WEBHOOK_AMOUNT_MISMATCH",
            "Webhook amount/currency does not match the transaction's expected values.",
            details={
                "expected_amount_paise": txn.amount_paise, "received_amount_paise": payload.amount_paise,
                "expected_currency": txn.currency, "received_currency": payload.currency,
            },
        )

    event = EVENT_TYPE_TO_STATE_EVENT.get(payload.event_type)
    if event is None:
        return JSONResponse(status_code=200, content={"status": "acknowledged_unrecognized_event_type"})

    try:
        txn = state_machine.transition(
            db, txn.id, event,
            gateway_reference=payload.gateway_reference,
            gateway_response=redact_gateway_response(
                {"source": "webhook", "gateway": gateway, "event_type": payload.event_type}
            ),
            created_by=f"webhook:{gateway}",
        )
    except InvalidStateTransitionException:
        # Duplicate/out-of-order webhook arriving after the transaction
        # already resolved another way (FS-02/FS-06) -- already logged as
        # REJECTED_TRANSITION by the state machine itself. Acknowledged,
        # not an error.
        return JSONResponse(status_code=200, content={"status": "acknowledged_no_op_invalid_transition"})

    return JSONResponse(
        status_code=200,
        content={"status": "processed", "transaction_id": str(txn.id), "new_state": txn.state},
    )


@router.post("/razorpay")
async def razorpay_webhook(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    return await _handle_webhook("razorpay", request, db)


@router.post("/stripe")
async def stripe_webhook(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    return await _handle_webhook("stripe", request, db)


@router.post("/payu")
async def payu_webhook(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    return await _handle_webhook("payu", request, db)


@router.post("/upi")
async def upi_webhook(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    return await _handle_webhook("upi", request, db)
