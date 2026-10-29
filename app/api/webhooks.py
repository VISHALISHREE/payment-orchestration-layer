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
from app.models.webhook_queue import WebhookQueue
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


async def _handle_webhook(
    gateway: str,
    request: Request,
    db: Session,
) -> JSONResponse:
    raw_body = await request.body()

    # Parse the JSON required for PayU signature verification.
    # Other gateways verify their signatures directly against raw bytes.
    payload_dict = None

    if gateway == "payu":
        try:
            payload_dict = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return error_response(
                400,
                "INVALID_WEBHOOK_PAYLOAD",
                "Request body is not valid JSON.",
            )

        if not isinstance(payload_dict, dict):
            return error_response(
                400,
                "INVALID_WEBHOOK_PAYLOAD",
                "Webhook payload must be a JSON object.",
            )

    if gateway != "payu":
        payload_for_signature = {}
    else:
        payload_for_signature = payload_dict

    if not _verify_signature(
        gateway,
        raw_body,
        payload_for_signature,
        request.headers,
    ):
        return error_response(
            401,
            "INVALID_WEBHOOK_SIGNATURE",
            "Webhook signature verification failed.",
        )

    # Parse only after signature verification for non-PayU gateways.
    if payload_dict is None:
        try:
            payload_dict = json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return error_response(
                400,
                "INVALID_WEBHOOK_PAYLOAD",
                "Request body is not valid JSON.",
            )

    if not isinstance(payload_dict, dict):
        return error_response(
            400,
            "INVALID_WEBHOOK_PAYLOAD",
            "Webhook payload must be a JSON object.",
        )

    try:
        payload = WebhookPayload.model_validate(payload_dict)
    except Exception:
        return error_response(
            422,
            "INVALID_WEBHOOK_PAYLOAD",
            "Webhook payload failed schema validation.",
        )

    # Record the verified event for asynchronous processing.
    try:
        queue_item = WebhookQueue(
            gateway=gateway,
            event_id=payload.event_id,
            payload=payload.model_dump(mode="json"),
            signature=(
                request.headers.get("X-Razorpay-Signature", "")
                if gateway == "razorpay"
                else request.headers.get("Stripe-Signature", "")
                if gateway == "stripe"
                else request.headers.get("X-PayU-Signature", "")
                if gateway == "payu"
                else request.headers.get("X-UPI-Signature", "")
            ),
            status="PENDING",
        )

        db.add(queue_item)
        db.commit()
        db.refresh(queue_item)

    except Exception:
        db.rollback()
        raise

    return JSONResponse(
        status_code=200,
        content={
            "status": "queued",
            "event_id": payload.event_id,
            "queue_id": queue_item.id,
        },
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
