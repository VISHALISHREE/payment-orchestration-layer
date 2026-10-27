"""PII and secret redaction for gateway responses -- PDF Section A2.3
("Full gateway response payload (PII redacted)") and the explicit Day 3-4
deliverable ("Implement the PII sanitisation function for gateway response
logging"). Specification for this was written early (see
docs/architecture.md Section 6.4) but the function itself was deferred and
never built until now -- this closes that gap.

Where this MUST run (per the architecture.md spec, still true): inside
each call site that is about to pass a gateway-response-shaped dict to
`TransactionStateMachine.transition()` / `log_non_transition_event()`
(the `gateway_response` kwarg, persisted into `transaction_state_log`), or
to any webhook-payload persistence. This project's current mock gateways
return a deliberately minimal dict (`{"category": ..., "raw_provider_status":
...}`) with no real PII in it today -- but the PDF's own schema (Section
A2.3) describes `gateway_response` as "Full gateway response payload," and
a real gateway integration would include card/UPI/customer data. This
function is applied at every such call site regardless (see
app/api/payments.py, app/api/payment_operations.py, app/api/webhooks.py)
so the redaction boundary exists NOW, before it's ever needed for real,
rather than being bolted on later under pressure.
"""

from __future__ import annotations

import re
from typing import Any

# Keys whose entire value must be dropped (never even partially shown) --
# CVV/CVC must never be stored or logged at all, not even redacted-in-place.
_DROP_ENTIRELY = {
    "cvv", "cvc", "cvv2", "card_cvv", "security_code", "password", "pwd",
}

# Keys that look like a generic secret/credential -- fully masked, not
# partially shown (no safe "last 4" for a secret token).
_SECRET_KEY_PATTERN = re.compile(
    r"(secret|token|api[_-]?key|access[_-]?key|bearer|signing[_-]?key|private[_-]?key)",
    re.IGNORECASE,
)

# Keys holding a card number / PAN -- keep only the last 4 digits.
_CARD_NUMBER_KEYS = {"card_number", "pan", "number", "card_pan"}

# Keys holding a UPI VPA -- mask the local part, keep the handle.
_VPA_KEYS = {"vpa", "upi_vpa", "payer_vpa", "payee_vpa"}

# Generic customer-PII keys -- redacted outright (not needed in the audit
# trail; the merchant's own system is the source of truth for customer PII).
_GENERIC_PII_KEYS = {
    "name", "customer_name", "full_name", "email", "customer_email",
    "phone", "phone_number", "customer_phone", "address",
}

_REDACTED = "[REDACTED]"


def _redact_card_number(value: str) -> str:
    digits = "".join(c for c in value if c.isdigit())
    if len(digits) < 4:
        return _REDACTED
    return f"{'*' * (len(digits) - 4)}{digits[-4:]}"


def _redact_vpa(value: str) -> str:
    local, sep, handle = value.partition("@")
    if not sep:
        return _REDACTED
    if len(local) <= 2:
        masked_local = local[:1] + "•" * max(len(local) - 1, 0)
    else:
        masked_local = local[:2] + "•" * (len(local) - 2)
    return f"{masked_local}@{handle}"


def redact_gateway_response(data: Any) -> Any:
    """Recursively redact a gateway-response-shaped structure (dict, with
    possibly nested dicts/lists) before it is persisted to
    transaction_state_log.gateway_response or passed to any logger/exception
    message. Non-dict/list leaves (and keys not recognized as sensitive)
    pass through unchanged -- this is a targeted redaction, not a blanket
    one, so legitimate audit fields (category, raw_provider_status, gateway
    reference, amounts, timestamps) remain visible for debugging.

    Recognized key names are matched case-insensitively and regardless of
    nesting depth, since a real gateway payload's sensitive fields can
    appear several levels deep (e.g. payload["card"]["number"]).
    """
    if isinstance(data, dict):
        redacted: dict[str, Any] = {}
        for key, value in data.items():
            key_lower = str(key).lower()
            if key_lower in _DROP_ENTIRELY:
                redacted[key] = _REDACTED
            elif _SECRET_KEY_PATTERN.search(key_lower):
                redacted[key] = _REDACTED
            elif key_lower in _CARD_NUMBER_KEYS and isinstance(value, str):
                redacted[key] = _redact_card_number(value)
            elif key_lower in _VPA_KEYS and isinstance(value, str):
                redacted[key] = _redact_vpa(value)
            elif key_lower in _GENERIC_PII_KEYS:
                redacted[key] = _REDACTED
            else:
                redacted[key] = redact_gateway_response(value)
        return redacted
    if isinstance(data, list):
        return [redact_gateway_response(item) for item in data]
    return data
