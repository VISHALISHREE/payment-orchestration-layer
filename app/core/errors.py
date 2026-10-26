"""Shared helper for building the PDF Section A7.2 standard error envelope.

{"error": {"code", "message", "details", "request_id", "timestamp"}}

Used by every API route's error responses so error shape stays consistent
project-wide, per the PDF's explicit requirement not to leak gateway- or
exception-specific messages directly to callers.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from fastapi.responses import JSONResponse

from app.schemas.payment import ErrorDetail, ErrorResponse


def error_response(
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> JSONResponse:
    envelope = ErrorResponse(
        error=ErrorDetail(
            code=code,
            message=message,
            details=details,
            request_id=f"req_{uuid.uuid4().hex[:16]}",
            timestamp=datetime.datetime.now(datetime.timezone.utc),
        )
    )
    return JSONResponse(status_code=status_code, content=envelope.model_dump(mode="json"))
