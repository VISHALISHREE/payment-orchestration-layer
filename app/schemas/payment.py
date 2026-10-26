"""Pydantic request/response schemas for the payments API.

`PaymentCreateRequest.gateway` is an explicit, required field naming one of
the four mock adapters directly -- a deliberate stand-in for gateway
selection until the real routing engine (PDF Section A3) exists. This is
NOT the routing engine; it performs no scoring or health-awareness, it is
just "which adapter to call," decided by the caller.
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
    gateway: GatewayName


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
