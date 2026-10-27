"""Pydantic request/response schemas for the payments API.

`PaymentCreateRequest.gateway` is now OPTIONAL (Phase 4): if provided, it
is honored exactly as before (useful for FS-xx scenario tests that target
a specific mock gateway's behavior directly). If omitted, the real
GatewayRouter (app/services/router.py, PDF Section A3) selects one based
on live scoring + circuit breaker state. Both paths go through the same
downstream code -- explicit selection is not a separate, lesser-tested
path, just a way to skip routing for a specific test.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

GatewayName = Literal["razorpay", "stripe", "payu", "upi"]


class PaymentCreateRequest(BaseModel):
    # merchant_id is intentionally NOT a field here: the merchant is
    # derived from the authenticated API key (app/core/auth.py), never
    # from client-supplied input -- see
    # docs/adr/ADR-003-api-key-authentication.md.
    merchant_order_id: str = Field(min_length=1, max_length=255)
    amount_paise: int = Field(gt=0)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    payment_method: str | None = None
    gateway: GatewayName | None = None


class PaymentResponse(BaseModel):
    id: uuid.UUID
    merchant_order_id: str
    amount_paise: int
    captured_amount_paise: int | None = None
    currency: str
    state: str
    gateway: str | None
    gateway_reference: str | None
    # None for a plain GET (no gateway call just happened); populated by
    # every endpoint that just made one (create/capture/void/refund).
    outcome_category: str | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime


class CaptureRequest(BaseModel):
    # None = capture the full remaining authorized amount.
    amount_paise: int | None = Field(default=None, gt=0)


class VoidRequest(BaseModel):
    reason: str | None = None


class RefundRequest(BaseModel):
    # None = refund the full captured amount.
    amount_paise: int | None = Field(default=None, gt=0)
    reason: str | None = None


class RefundResponse(BaseModel):
    id: uuid.UUID
    transaction_id: uuid.UUID
    amount_paise: int
    state: str
    reason: str | None
    gateway_refund_id: str | None
    outcome_category: str | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime


class TimelineEntryResponse(BaseModel):
    id: uuid.UUID
    from_state: str | None
    to_state: str
    event: str
    gateway_reference: str | None
    created_at: datetime.datetime
    created_by: str | None


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: dict[str, Any] | None = None
    request_id: str
    timestamp: datetime.datetime


class ErrorResponse(BaseModel):
    """Matches the PDF's Section A7.2 standard error envelope exactly."""

    error: ErrorDetail
