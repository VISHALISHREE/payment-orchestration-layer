"""POST /api/v1/webhooks/{razorpay,stripe,payu,upi} -- PDF Section A5 and
A8.3 (Dead Letter Queue pattern).

Pipeline (PDF Section A5.2), durable-queue-backed, not synchronous:

  raw body bytes -> signature verification -> parse + validate payload
  shape -> durably enqueue into `webhook_queue` (status PENDING), commit,
  acknowledge 200 "queued" -> [returns here; a separate process,
  app/worker.py, claims and processes the item asynchronously -- see
  that module and app/services/webhook_queue.py for the claim/dedup/
  amount-cross-check/state-transition/retry/DLQ logic].

This endpoint's own job ends at "durably recorded, not yet processed" --
everything past signature+shape validation (deduplication against
processed_webhook_events, the amount/currency cross-check that is the
direct fix for this project's own C4 "Webhook Replay Fraud" case study,
mapping event_type to a state machine event, applying the transition)
happens in app/services/webhook_queue.py's process_claimed_webhook(),
run by app/worker.py. See docs/webhook-queue.md for the full
architecture, retry/backoff, and DLQ design.

Safety invariants that still apply at THIS layer (before the item is
even enqueued):
- Signature verification ALWAYS happens first, against the raw body
  bytes, before any parsing or processing -- an attacker who can't
  produce a valid signature never reaches application logic, and nothing
  unverified is ever written to webhook_queue.
- The queue insert is durably committed (`db.commit()`) BEFORE the 200
  acknowledgement is returned -- a crash after acknowledging but before
  committing can never happen; a crash before the commit means the
  gateway never got a 200 and will redeliver, which is the correct
  at-least-once behavior this project's own deduplication (in
  process_claimed_webhook) already handles.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.config import WEBHOOK_SECRETS
from app.core.errors import error_response
from app.db.session import get_db
from app.models.webhook_queue import WebhookQueue
from app.schemas.webhook import WebhookPayload
from app.webhooks.signatures import verify_payu, verify_razorpay, verify_stripe, verify_upi

router = APIRouter(prefix="/api/v1/webhooks", tags=["webhooks"])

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
