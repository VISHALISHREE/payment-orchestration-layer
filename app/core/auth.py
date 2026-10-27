"""API-key authentication -- PDF Section A7.1 (Day 11-12: "Implement
authentication middleware (API key based)").

Design:
- The caller's merchant identity comes ONLY from the `Authorization: Bearer
  <raw_api_key>` header, verified against `merchants.api_key_hash` (SHA-256
  of the raw key -- the same one-way hash scheme the `merchants` table
  already used before this module existed, per app/models/merchant.py).
- `merchant_id` is never trusted from a request body again: PaymentCreateRequest
  no longer has a merchant_id field at all (see app/schemas/payment.py), and
  every endpoint that previously read `body.merchant_id` now uses
  `current_merchant.id` from this dependency instead.
- Cross-tenant authorization (a merchant reading/mutating another merchant's
  transaction) is enforced separately, per call site, by comparing
  `transaction.merchant_id == current_merchant.id` -- see
  app/api/payment_operations.py's `_load_owned_transaction`. A mismatch
  returns the SAME 404 as a genuinely nonexistent transaction, not a 403,
  so a caller cannot use this API to probe which transaction IDs exist
  under another merchant's account.

Known limitation (documented, not silently omitted): there is no merchant
self-service "create account / rotate key" endpoint in this project --
merchants and their api_key_hash are provisioned directly in the database
(e.g. via the `merchant` test fixture, or a manual INSERT). Building
merchant onboarding was out of scope for the audited requirement ("API-key
based auth middleware"), which is about verifying a presented key, not
issuing one.
"""

from __future__ import annotations

import hashlib

from fastapi import Depends, Header
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.exceptions import AuthenticationError
from app.db.session import get_db
from app.models.merchant import Merchant


def hash_api_key(raw_key: str) -> str:
    """SHA-256 hex digest of a raw API key -- the same one-way hash stored
    in merchants.api_key_hash. Not a password hash (no per-key salt): API
    keys are high-entropy, randomly generated, machine-held credentials,
    not user-chosen passwords, so a fast, unsalted cryptographic hash is
    the conventional choice for this use case (same approach GitHub,
    Stripe, etc. use for API tokens) -- salting would require storing and
    looking up by salt, defeating the point of an indexable equality
    lookup during authentication.
    """
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def get_current_merchant(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> Merchant:
    """FastAPI dependency: resolves and returns the Merchant that owns the
    presented API key, or raises AuthenticationError (-> 401, PDF A7.2
    envelope, via the handler registered in app/main.py).
    """
    if not authorization:
        raise AuthenticationError("missing Authorization header (expected 'Bearer <api_key>')")
    scheme, _, raw_key = authorization.partition(" ")
    if scheme.lower() != "bearer" or not raw_key:
        raise AuthenticationError("malformed Authorization header (expected 'Bearer <api_key>')")

    key_hash = hash_api_key(raw_key)
    merchant = db.execute(select(Merchant).where(Merchant.api_key_hash == key_hash)).scalar_one_or_none()
    if merchant is None:
        raise AuthenticationError("invalid API key")
    return merchant
