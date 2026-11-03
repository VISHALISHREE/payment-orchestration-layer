"""Tests for POST /api/v1/webhooks/{gateway} (app/api/webhooks.py).

Uses the `client` fixture (requests run inside the test's own rollback
savepoint, see tests/conftest.py) plus `make_transaction` to set up a
transaction with a known gateway_reference to target.
"""
from app.models.webhook_queue import WebhookQueue
from app.services.webhook_queue import claim_next_webhook, process_claimed_webhook

import hashlib
import hmac
import json
import time
import uuid

import pytest
from sqlalchemy import select

from app.core.config import WEBHOOK_SECRETS
from app.models.processed_webhook_event import ProcessedWebhookEvent
from app.models.transaction_state_log import TransactionStateLog


def sign_razorpay(body: bytes, secret: str) -> dict:
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"X-Razorpay-Signature": sig}


def sign_stripe(body: bytes, secret: str) -> dict:
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return {"Stripe-Signature": f"t={ts},v1={sig}"}


def sign_payu(payload: dict, secret: str) -> dict:
    fields = "|".join(
        str(payload.get(k, "")) for k in ("event_id", "gateway_reference", "amount_paise", "event_type")
    )
    sig = hashlib.sha512(f"{fields}|{secret}".encode()).hexdigest()
    return {"X-PayU-Signature": sig}


def sign_upi(body: bytes, secret: str) -> dict:
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return {"X-UPI-Signature": sig}


SIGNERS = {"razorpay": sign_razorpay, "stripe": sign_stripe, "payu": sign_payu, "upi": sign_upi}


def post_webhook(client, gateway, payload, *, bad_signature=False):
    body_bytes = json.dumps(payload).encode()
    secret = WEBHOOK_SECRETS[gateway] if not bad_signature else "wrong-secret"
    if gateway == "payu":
        headers = sign_payu(payload, secret)
    else:
        headers = SIGNERS[gateway](body_bytes, secret)
    headers["Content-Type"] = "application/json"
    return client.post(f"/api/v1/webhooks/{gateway}", content=body_bytes, headers=headers)

def process_next_queued_webhook(db_session):
    """Process one queued webhook synchronously inside the test DB session."""
    item = claim_next_webhook(db_session)

    assert item is not None, "Expected a queued webhook to be available"

    webhook_id = item.id
    process_claimed_webhook(db_session, webhook_id)

    db_session.refresh(item)
    return item

def webhook_payload(gateway_reference, amount_paise=10000, event_type="payment.authorized", event_id=None):
    return {
        "event_id": event_id or ("evt_" + uuid.uuid4().hex),
        "event_type": event_type,
        "gateway_reference": gateway_reference,
        "amount_paise": amount_paise,
        "currency": "INR",
    }


# ---------------------------------------------------------------------------
# 1. Valid signature + valid event -> processed, across all 4 gateways
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("gateway", ["razorpay", "stripe", "payu", "upi"])
def test_valid_webhook_transitions_the_transaction(
    client, db_session, make_transaction, gateway
):
    ref = "mock_" + gateway + "_" + uuid.uuid4().hex[:12]

    txn = make_transaction(
        state="AUTH_INITIATED",
        gateway=gateway,
        gateway_reference=ref,
        amount_paise=10000,
    )

    resp = post_webhook(
        client, gateway, webhook_payload(ref, amount_paise=10000)
    )

    assert resp.status_code == 200
    assert resp.json()["status"] == "queued"

    process_next_queued_webhook(db_session)

    db_session.refresh(txn)
    assert txn.state == "AUTHORISED"

# ---------------------------------------------------------------------------
# 2. Invalid signature
# ---------------------------------------------------------------------------


def test_invalid_signature_is_rejected(client, make_transaction):
    ref = "mock_razorpay_" + uuid.uuid4().hex[:12]
    make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference=ref, amount_paise=10000)

    resp = post_webhook(client, "razorpay", webhook_payload(ref), bad_signature=True)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "INVALID_WEBHOOK_SIGNATURE"


def test_invalid_signature_does_not_transition_or_record_the_event(client, db_session, make_transaction):
    ref = "mock_razorpay_" + uuid.uuid4().hex[:12]
    txn = make_transaction(state="AUTH_INITIATED", gateway="razorpay", gateway_reference=ref, amount_paise=10000)
    payload = webhook_payload(ref)

    post_webhook(client, "razorpay", payload, bad_signature=True)

    db_session.refresh(txn)
    assert txn.state == "AUTH_INITIATED"  # untouched
    recorded = db_session.execute(
        select(ProcessedWebhookEvent).where(ProcessedWebhookEvent.event_id == payload["event_id"])
    ).scalar_one_or_none()
    assert recorded is None  # never got past signature verification


# ---------------------------------------------------------------------------
# 3. Deduplication (FS-02)
# ---------------------------------------------------------------------------


def test_duplicate_event_id_is_ignored_not_reprocessed(
    client, db_session, make_transaction
):
    ref = "mock_razorpay_" + uuid.uuid4().hex[:12]

    txn = make_transaction(
        state="AUTH_INITIATED",
        gateway="razorpay",
        gateway_reference=ref,
        amount_paise=10000,
    )

    payload = webhook_payload(ref)

    first = post_webhook(client, "razorpay", payload)
    assert first.status_code == 200
    assert first.json()["status"] == "queued"

    process_next_queued_webhook(db_session)

    second = post_webhook(client, "razorpay", payload)
    assert second.status_code == 200
    assert second.json()["status"] == "queued"

    process_next_queued_webhook(db_session)

    db_session.refresh(txn)
    assert txn.state == "AUTHORISED"

    logs = db_session.execute(
        select(TransactionStateLog).where(
            TransactionStateLog.transaction_id == txn.id,
            TransactionStateLog.event == "AUTHORISED",
        )
    ).scalars().all()

    assert len(logs) == 1

    # Exactly one AUTHORISED transition was ever recorded, not three.
    logs = db_session.execute(
        select(TransactionStateLog).where(
            TransactionStateLog.transaction_id == txn.id, TransactionStateLog.event == "AUTHORISED"
        )
    ).scalars().all()
    assert len(logs) == 1


# ---------------------------------------------------------------------------
# 4. Out-of-order / already-resolved transaction (FS-06)
# ---------------------------------------------------------------------------


def test_webhook_after_transaction_already_resolved_is_acknowledged_not_errored(
    client, db_session, make_transaction
):
    ref = "mock_razorpay_" + uuid.uuid4().hex[:12]

    txn = make_transaction(
        state="AUTHORISED",
        gateway="razorpay",
        gateway_reference=ref,
        amount_paise=10000,
    )

    resp = post_webhook(
        client,
        "razorpay",
        webhook_payload(ref, event_type="payment.authorized"),
    )

    assert resp.status_code == 200
    assert resp.json()["status"] == "queued"

    process_next_queued_webhook(db_session)

    db_session.refresh(txn)
    assert txn.state == "AUTHORISED"

    rejected = db_session.execute(
        select(TransactionStateLog).where(
            TransactionStateLog.transaction_id == txn.id,
            TransactionStateLog.event == "REJECTED_TRANSITION",
        )
    ).scalars().all()

    assert len(rejected) == 1

# ---------------------------------------------------------------------------
# 5. Amount/currency mismatch (C4 "Webhook Replay Fraud")
# ---------------------------------------------------------------------------


def test_amount_mismatch_is_rejected_and_does_not_transition(
    client, db_session, make_transaction
):
    ref = "mock_razorpay_" + uuid.uuid4().hex[:12]

    txn = make_transaction(
        state="AUTH_INITIATED",
        gateway="razorpay",
        gateway_reference=ref,
        amount_paise=50000,
    )

    resp = post_webhook(
        client,
        "razorpay",
        webhook_payload(ref, amount_paise=1000),
    )

    assert resp.status_code == 200
    assert resp.json()["status"] == "queued"

    item = process_next_queued_webhook(db_session)

    db_session.refresh(txn)
    assert txn.state == "AUTH_INITIATED"

    assert item.status == "DLQ"


# ---------------------------------------------------------------------------
# 6. No matching transaction / unrecognized event_type
# ---------------------------------------------------------------------------


def test_webhook_for_unknown_gateway_reference_is_acknowledged(
    client, db_session
):
    resp = post_webhook(
        client,
        "razorpay",
        webhook_payload("mock_razorpay_" + uuid.uuid4().hex),
    )

    assert resp.status_code == 200
    assert resp.json()["status"] == "queued"

    item = process_next_queued_webhook(db_session)

    assert item.status == "FAILED"
    assert item.retry_count == 1

# ---------------------------------------------------------------------------
# 7. Malformed body
# ---------------------------------------------------------------------------


def test_malformed_json_body_is_400(client):
    secret = WEBHOOK_SECRETS["razorpay"]
    body = b"not-valid-json{{{"
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    resp = client.post(
        "/api/v1/webhooks/razorpay", content=body,
        headers={"X-Razorpay-Signature": sig, "Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "INVALID_WEBHOOK_PAYLOAD"


def test_payu_malformed_json_body_is_400(client):
    body = b"not-valid-json{{{"
    # PayU parses the body BEFORE signature verification (its signature is
    # computed over specific fields extracted from the parsed JSON, not
    # the raw bytes) -- the malformed-JSON 400 fires before any signature
    # is even checked, so the header value here is irrelevant.
    resp = client.post(
        "/api/v1/webhooks/payu", content=body,
        headers={"X-PayU-Signature": "irrelevant", "Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "INVALID_WEBHOOK_PAYLOAD"


def test_payu_non_object_json_body_is_400(client):
    body = b"42"  # valid JSON, not a JSON object
    resp = client.post(
        "/api/v1/webhooks/payu", content=body,
        headers={"X-PayU-Signature": "irrelevant", "Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "INVALID_WEBHOOK_PAYLOAD"


def test_non_payu_non_object_json_body_is_400(client):
    secret = WEBHOOK_SECRETS["razorpay"]
    body = b"42"  # valid JSON, not a JSON object -- must still pass signature
    # verification first (computed over the raw bytes) before this project
    # ever inspects the parsed shape.
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    resp = client.post(
        "/api/v1/webhooks/razorpay", content=body,
        headers={"X-Razorpay-Signature": sig, "Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "INVALID_WEBHOOK_PAYLOAD"


def test_payload_missing_required_field_is_422(client):
    secret = WEBHOOK_SECRETS["razorpay"]
    # Valid JSON object, correctly signed, but missing the required
    # amount_paise field -- caught by WebhookPayload's own schema
    # validation, not by anything gateway-specific.
    body = json.dumps({
        "event_id": "evt_missing_field",
        "event_type": "payment.authorized",
        "gateway_reference": "mock_razorpay_x",
    }).encode()
    sig = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    resp = client.post(
        "/api/v1/webhooks/razorpay", content=body,
        headers={"X-Razorpay-Signature": sig, "Content-Type": "application/json"},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_WEBHOOK_PAYLOAD"


def test_unrecognized_event_type_is_acknowledged_without_transitioning(
    client, db_session, make_transaction
):
    ref = "mock_razorpay_" + uuid.uuid4().hex[:12]

    txn = make_transaction(
        state="AUTH_INITIATED",
        gateway="razorpay",
        gateway_reference=ref,
        amount_paise=10000,
    )

    resp = post_webhook(
        client,
        "razorpay",
        webhook_payload(ref, event_type="payment.some_unknown_event"),
    )

    assert resp.status_code == 200
    assert resp.json()["status"] == "queued"

    item = process_next_queued_webhook(db_session)

    db_session.refresh(txn)
    assert txn.state == "AUTH_INITIATED"
    assert item.status == "COMPLETED"