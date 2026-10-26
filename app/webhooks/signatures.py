"""Per-gateway webhook signature verification.

All four of these are MOCK schemes against TEST-ONLY secrets
(app/core/config.py WEBHOOK_SECRETS) -- there is no real gateway account
behind this project. They are written to be *correct in construction*
(the point this project's own docs/errors-found.md Error #3 and the C4
"Webhook Replay Fraud" case study exist to teach), not to byte-for-byte
replicate a real provider's exact field order:

- Razorpay/Stripe/UPI: HMAC verified against the RAW request body bytes,
  never a re-parsed-then-re-serialized object. This is the direct fix for
  the bug the PDF's own Section A5.3 example contains (hashing
  JSON.stringify(body) instead of the raw body -- docs/errors-found.md
  Error candidate, flagged during the original Phase 1 PDF review): a
  re-serialization can reorder keys or change whitespace, breaking a
  signature that was computed over the original bytes.
- PayU: a salted SHA-512 digest of a field string, NOT HMAC -- this is
  the direct fix for docs/errors-found.md Error #3 (the PDF mislabels
  PayU's real checksum scheme as "HMAC-SHA512"; PayU's actual mechanism
  is `SHA-512(fields + salt)`, a different, non-HMAC construction).

Every comparison uses a timing-safe compare (`hmac.compare_digest`),
never `==`, per the PDF's own Section A5.3 warning.
"""

from __future__ import annotations

import hashlib
import hmac


def verify_razorpay(raw_body: bytes, signature: str, secret: str) -> bool:
    if not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)


def verify_stripe(raw_body: bytes, signature_header: str, secret: str) -> bool:
    """Stripe's real scheme: header is `t=<timestamp>,v1=<signature>`;
    the signed payload is `"{timestamp}.{raw_body}"`, HMAC-SHA256'd with
    the webhook secret. Malformed/missing header -> reject.
    """
    if not signature_header:
        return False
    parts = dict(
        item.split("=", 1) for item in signature_header.split(",") if "=" in item
    )
    timestamp = parts.get("t")
    provided_signature = parts.get("v1")
    if not timestamp or not provided_signature:
        return False
    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided_signature, expected)


def verify_payu(fields: str, signature: str, salt: str) -> bool:
    """PayU: SHA-512(fields + "|" + salt) -- see module docstring. `fields`
    is a caller-constructed pipe-delimited string of the payload's own
    business fields (event_id|gateway_reference|amount_paise|event_type),
    a simplified stand-in for PayU's real, more elaborate field set
    (txnid|amount|productinfo|firstname|email|udf1..udf5) -- not
    independently verified against PayU's exact production field order
    (out of scope for a mock integration), but correct in construction:
    a salted hash, never HMAC.
    """
    if not signature:
        return False
    expected = hashlib.sha512(f"{fields}|{salt}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(signature, expected)


def verify_upi(raw_body: bytes, signature: str, secret: str) -> bool:
    """UPI/NPCI's real scheme is a PKI-based digital signature (PDF
    Section A1.3: "Digital signature (NPCI cert)"), not a shared-secret
    HMAC -- and this project's own research
    (docs/provider-behavior-research.md Section 4) found no single public
    merchant API to verify a real scheme against, since UPI integration
    is aggregator-dependent and no aggregator has been chosen. HMAC-SHA256
    is used here as a representative, genuinely-verified mock mechanism
    (a real aggregator would supply its own equivalent), not a claim that
    this replicates NPCI's actual PKI signing -- documented here rather
    than silently assumed correct.
    """
    if not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)
