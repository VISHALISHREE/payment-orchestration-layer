"""Webhook payload schema -- deliberately uniform across all four mock
gateways (event_id/event_type/gateway_reference/amount_paise/currency).
Real gateways each have their own JSON shape; since these are mock
endpoints whose job is to exercise THIS project's signature/dedup/
state-update logic (not to byte-for-byte replicate four different real
schemas), one shared shape keeps the test harness simple while still
exercising every safety property a real integration would need.
"""

from __future__ import annotations

from pydantic import BaseModel


class WebhookPayload(BaseModel):
    event_id: str
    event_type: str  # e.g. "payment.authorized", "payment.captured", "payment.failed", "payment.refunded"
    gateway_reference: str
    amount_paise: int
    currency: str = "INR"
