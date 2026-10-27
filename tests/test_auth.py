"""Tests for app/core/auth.py (API-key authentication) and the
merchant-level authorization it enables -- PDF Section A7.1 Day 11-12.

Uses the `client` fixture (authenticated as `merchant` by default, see
tests/conftest.py), overriding/removing the Authorization header per call
to exercise unauthenticated and wrong-merchant paths.
"""

from __future__ import annotations

import uuid

from tests.conftest import make_merchant_with_key
from tests.test_payments_api import headers, payload


def test_missing_authorization_header_is_401(client, merchant):
    resp = client.post(
        "/api/v1/payments", json=payload(merchant), headers={**headers(), "Authorization": ""}
    )
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"


def test_malformed_authorization_header_is_401(client, merchant):
    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant),
        headers={**headers(), "Authorization": "NotBearer something"},
    )
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"


def test_unknown_api_key_is_401(client, merchant):
    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant),
        headers={**headers(), "Authorization": "Bearer not-a-real-key"},
    )
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"


def test_merchant_id_in_request_body_is_ignored_identity_comes_from_auth(client, db_session, merchant):
    """Even if a client supplies a merchant_id-looking field in the body
    (harmless -- PaymentCreateRequest no longer declares that field, extra
    keys are silently ignored by Pydantic), the created transaction must
    belong to the AUTHENTICATED merchant, never a client-asserted one.
    """
    from app.models.transaction import Transaction

    spoofed_id = str(uuid.uuid4())
    resp = client.post(
        "/api/v1/payments",
        json={**payload(merchant), "merchant_id": spoofed_id},
        headers=headers(mock_response="success"),
    )
    assert resp.status_code == 201
    txn = db_session.get(Transaction, uuid.UUID(resp.json()["id"]))
    assert str(txn.merchant_id) == str(merchant.id)
    assert str(txn.merchant_id) != spoofed_id


def test_merchant_cannot_read_another_merchants_transaction(client, db_session, merchant):
    """Cross-tenant authorization: a payment created by `merchant` must be
    invisible (404, not 403 -- see app/api/payment_operations.py's
    _load_owned_transaction docstring) to a DIFFERENT authenticated
    merchant, even though the transaction genuinely exists.
    """
    created = client.post("/api/v1/payments", json=payload(merchant), headers=headers(mock_response="success"))
    assert created.status_code == 201
    payment_id = created.json()["id"]

    other = make_merchant_with_key(db_session, name="Other merchant (auth test)")
    resp = client.get(f"/api/v1/payments/{payment_id}", headers={"Authorization": f"Bearer {other.raw_api_key}"})
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "TRANSACTION_NOT_FOUND"

    # The OWNING merchant can still read it fine (default client auth).
    owner_resp = client.get(f"/api/v1/payments/{payment_id}")
    assert owner_resp.status_code == 200


def test_merchant_cannot_capture_another_merchants_transaction(client, db_session, merchant):
    created = client.post("/api/v1/payments", json=payload(merchant), headers=headers(mock_response="success"))
    payment_id = created.json()["id"]

    other = make_merchant_with_key(db_session, name="Other merchant (capture test)")
    resp = client.post(
        f"/api/v1/payments/{payment_id}/capture",
        json={},
        headers={"Authorization": f"Bearer {other.raw_api_key}", "Idempotency-Key": "idem-" + uuid.uuid4().hex},
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "TRANSACTION_NOT_FOUND"


def test_reconciliation_trigger_requires_auth(client):
    resp = client.post("/api/v1/reconciliation/trigger", headers={"Authorization": ""})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "UNAUTHORIZED"


def test_gateway_and_routing_config_endpoints_require_auth(client):
    assert client.get("/api/v1/gateways", headers={"Authorization": ""}).status_code == 401
    assert client.get("/api/v1/routing/config", headers={"Authorization": ""}).status_code == 401
    assert client.get("/api/v1/analytics/volume", headers={"Authorization": ""}).status_code == 401


def test_get_payment_by_merchant_order_id_is_merchant_scoped(client, db_session, merchant):
    body = payload(merchant)
    created = client.post("/api/v1/payments", json=body, headers=headers(mock_response="success"))
    assert created.status_code == 201

    found = client.get("/api/v1/payments", params={"merchant_order_id": body["merchant_order_id"]})
    assert found.status_code == 200
    assert found.json()["id"] == created.json()["id"]

    other = make_merchant_with_key(db_session, name="Other merchant (lookup test)")
    not_found = client.get(
        "/api/v1/payments",
        params={"merchant_order_id": body["merchant_order_id"]},
        headers={"Authorization": f"Bearer {other.raw_api_key}"},
    )
    assert not_found.status_code == 404
