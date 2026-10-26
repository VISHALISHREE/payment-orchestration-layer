"""Tests for app/webhooks/signatures.py. Pure unit tests, no database."""

import hashlib
import hmac
import time

from app.webhooks.signatures import verify_payu, verify_razorpay, verify_stripe, verify_upi

SECRET = "test-secret"
BODY = b'{"event_id":"evt_1","amount_paise":1000}'


def sign_razorpay(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def sign_stripe(body: bytes, secret: str, timestamp: str) -> str:
    signed_payload = f"{timestamp}.".encode() + body
    sig = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={sig}"


def sign_payu(fields: str, salt: str) -> str:
    return hashlib.sha512(f"{fields}|{salt}".encode()).hexdigest()


def sign_upi(body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# Razorpay
# ---------------------------------------------------------------------------


def test_razorpay_valid_signature_accepted():
    assert verify_razorpay(BODY, sign_razorpay(BODY, SECRET), SECRET) is True


def test_razorpay_wrong_secret_rejected():
    assert verify_razorpay(BODY, sign_razorpay(BODY, "wrong-secret"), SECRET) is False


def test_razorpay_tampered_body_rejected():
    valid_sig = sign_razorpay(BODY, SECRET)
    tampered = b'{"event_id":"evt_1","amount_paise":9999999}'
    assert verify_razorpay(tampered, valid_sig, SECRET) is False


def test_razorpay_missing_signature_rejected():
    assert verify_razorpay(BODY, "", SECRET) is False


def test_razorpay_rejects_resigned_but_reserialized_body():
    # The exact bug this module's docstring (and docs/errors-found.md)
    # exists to prevent: a body that was re-serialized (different key
    # order / whitespace) must NOT verify against a signature computed
    # over the ORIGINAL raw bytes, even though it's "the same data."
    reordered = b'{"amount_paise":1000,"event_id":"evt_1"}'  # same data, different bytes
    valid_sig_for_original = sign_razorpay(BODY, SECRET)
    assert verify_razorpay(reordered, valid_sig_for_original, SECRET) is False


# ---------------------------------------------------------------------------
# Stripe
# ---------------------------------------------------------------------------


def test_stripe_valid_signature_accepted():
    ts = str(int(time.time()))
    header = sign_stripe(BODY, SECRET, ts)
    assert verify_stripe(BODY, header, SECRET) is True


def test_stripe_wrong_secret_rejected():
    ts = str(int(time.time()))
    header = sign_stripe(BODY, "wrong-secret", ts)
    assert verify_stripe(BODY, header, SECRET) is False


def test_stripe_malformed_header_rejected():
    assert verify_stripe(BODY, "not-a-valid-header", SECRET) is False
    assert verify_stripe(BODY, "", SECRET) is False
    assert verify_stripe(BODY, "t=123", SECRET) is False  # missing v1


def test_stripe_tampered_body_rejected():
    ts = str(int(time.time()))
    header = sign_stripe(BODY, SECRET, ts)
    tampered = b'{"event_id":"evt_1","amount_paise":9999999}'
    assert verify_stripe(tampered, header, SECRET) is False


# ---------------------------------------------------------------------------
# PayU
# ---------------------------------------------------------------------------


def test_payu_valid_signature_accepted():
    fields = "evt_1|mock_ref_123|1000|payment.captured"
    sig = sign_payu(fields, SECRET)
    assert verify_payu(fields, sig, SECRET) is True


def test_payu_wrong_salt_rejected():
    fields = "evt_1|mock_ref_123|1000|payment.captured"
    sig = sign_payu(fields, "wrong-salt")
    assert verify_payu(fields, sig, SECRET) is False


def test_payu_tampered_fields_rejected():
    fields = "evt_1|mock_ref_123|1000|payment.captured"
    sig = sign_payu(fields, SECRET)
    tampered_fields = "evt_1|mock_ref_123|9999999|payment.captured"
    assert verify_payu(tampered_fields, sig, SECRET) is False


def test_payu_missing_signature_rejected():
    assert verify_payu("evt_1|ref|1000|payment.captured", "", SECRET) is False


# ---------------------------------------------------------------------------
# UPI
# ---------------------------------------------------------------------------


def test_upi_valid_signature_accepted():
    assert verify_upi(BODY, sign_upi(BODY, SECRET), SECRET) is True


def test_upi_wrong_secret_rejected():
    assert verify_upi(BODY, sign_upi(BODY, "wrong-secret"), SECRET) is False


def test_upi_missing_signature_rejected():
    assert verify_upi(BODY, "", SECRET) is False
