"""Unit tests for app/core/redaction.py -- PDF Section A2.3 / Day 3-4 PII
sanitisation requirement. Feeds known fake secrets/PII (never real) and
asserts the raw values never appear anywhere in the output, including
nested inside JSON structures, per the testing plan in
docs/architecture.md Section 6.4.
"""

from __future__ import annotations

import json

from app.core.redaction import redact_gateway_response


def _rendered(data) -> str:
    """Serialize to a JSON string so assertions can check the raw secret
    never appears ANYWHERE in the output, not just at the top-level key
    we happen to check explicitly.
    """
    return json.dumps(data)


def test_cvv_is_dropped_entirely_not_just_masked():
    out = redact_gateway_response({"card": {"number": "4111111111111111", "cvv": "123"}})
    assert "123" not in _rendered(out)
    assert out["card"]["cvv"] == "[REDACTED]"


def test_card_number_keeps_only_last_four():
    out = redact_gateway_response({"card_number": "4111111111111111"})
    assert out["card_number"] == "************1111"
    assert "4111111111111111" not in _rendered(out)


def test_nested_pan_is_redacted():
    out = redact_gateway_response({"payment": {"source": {"pan": "5500000000000004"}}})
    assert "5500000000000004" not in _rendered(out)
    assert out["payment"]["source"]["pan"].endswith("0004")


def test_upi_vpa_local_part_is_masked_handle_preserved():
    out = redact_gateway_response({"vpa": "johndoe@okaxis"})
    assert out["vpa"] != "johndoe@okaxis"
    assert out["vpa"].endswith("@okaxis")
    assert "johndoe" not in _rendered(out)


def test_short_vpa_local_part_still_masked():
    out = redact_gateway_response({"vpa": "jo@okaxis"})
    assert "jo@okaxis" not in _rendered(out)
    assert out["vpa"].endswith("@okaxis")


def test_api_secret_and_tokens_fully_masked():
    out = redact_gateway_response(
        {"webhook_secret": "whsec_abc123", "access_token": "tok_live_xyz", "api_key": "sk_live_789"}
    )
    rendered = _rendered(out)
    assert "whsec_abc123" not in rendered
    assert "tok_live_xyz" not in rendered
    assert "sk_live_789" not in rendered


def test_password_is_dropped():
    out = redact_gateway_response({"password": "hunter2"})
    assert out["password"] == "[REDACTED]"
    assert "hunter2" not in _rendered(out)


def test_generic_customer_pii_redacted():
    out = redact_gateway_response(
        {"customer_name": "Jane Doe", "customer_email": "jane@example.com", "customer_phone": "9876543210"}
    )
    rendered = _rendered(out)
    assert "Jane Doe" not in rendered
    assert "jane@example.com" not in rendered
    assert "9876543210" not in rendered


def test_redaction_works_inside_lists():
    out = redact_gateway_response({"cards": [{"pan": "4111111111111111"}, {"pan": "5500000000000004"}]})
    rendered = _rendered(out)
    assert "4111111111111111" not in rendered
    assert "5500000000000004" not in rendered


def test_non_sensitive_fields_pass_through_unchanged():
    out = redact_gateway_response({"category": "confirmed_success", "raw_provider_status": "captured", "amount_paise": 10000})
    assert out == {"category": "confirmed_success", "raw_provider_status": "captured", "amount_paise": 10000}


def test_card_number_too_short_to_show_last_four_is_fully_redacted():
    out = redact_gateway_response({"card_number": "12"})
    assert out["card_number"] == "[REDACTED]"


def test_vpa_without_at_sign_is_fully_redacted():
    out = redact_gateway_response({"vpa": "not-a-valid-vpa"})
    assert out["vpa"] == "[REDACTED]"


def test_deeply_nested_mixed_structure_fully_redacted():
    payload = {
        "event": "payment.captured",
        "data": {
            "payment": {
                "card": {"number": "4111111111111111", "cvv": "999"},
                "customer": {"email": "secret@example.com", "vpa": "realuser@oksbi"},
            },
            "attempts": [{"api_key": "sk_abcdef"}],
        },
    }
    out = redact_gateway_response(payload)
    rendered = _rendered(out)
    for leaked in ("4111111111111111", "999", "secret@example.com", "realuser", "sk_abcdef"):
        assert leaked not in rendered
    # Non-sensitive structure/values survive.
    assert out["event"] == "payment.captured"
