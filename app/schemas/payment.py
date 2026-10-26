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
    merchant_id: uuid.UUID
    merchant_order_id: str = Field(min_length=1, max_length=255)
    amount_paise: int = Field(gt=0)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    payment_method: str | None = None
    gateway: GatewayName | None = None


class PaymentResponse(BaseModel):
    id: uuid.UUID
    merchant_order_id: str
    amount_paise: int
    currency: str
    state: str
    gateway: str | None
    gateway_reference: str | None
    outcome_category: str
    created_at: datetime.datetime
    updated_at: datetime.datetime


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: dict[str, Any] | None = None
    request_id: str
    timestamp: datetime.datetime


class ErrorResponse(BaseModel):
    """Matches the PDF's Section A7.2 standard error envelope exactly."""

    error: ErrorDetail
