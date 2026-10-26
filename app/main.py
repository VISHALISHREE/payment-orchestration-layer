from fastapi import FastAPI, Request

from app.api.payment_operations import router as payment_operations_router
from app.api.payments import router as payments_router
from app.api.reconciliation import router as reconciliation_router
from app.api.webhooks import router as webhooks_router
from app.core.errors import error_response
from app.core.exceptions import InvalidStateTransitionException, TransactionNotFoundError

app = FastAPI(title="Payment Orchestration Layer")
app.include_router(payments_router)
app.include_router(payment_operations_router)
app.include_router(webhooks_router)
app.include_router(reconciliation_router)


@app.get("/health")
def health_check():
    return {"status": "ok"}


# Global exception handlers: translate internal exceptions into the PDF
# Section A7.2 standard error envelope rather than leaking a raw traceback
# or an ad-hoc shape. These two should be rare in normal operation (the
# payments route's own fixed CREATED -> ROUTE_SELECTED -> AUTH_INITIATED
# sequence should never produce an invalid transition) -- they exist as a
# safety net for bugs, not an expected code path.
@app.exception_handler(InvalidStateTransitionException)
def handle_invalid_transition(request: Request, exc: InvalidStateTransitionException):
    return error_response(
        409,
        "INVALID_STATE_TRANSITION",
        str(exc),
        details={
            "transaction_id": str(exc.transaction_id),
            "from_state": exc.from_state,
            "attempted_event": exc.attempted_event,
            "valid_events": exc.valid_events,
        },
    )


@app.exception_handler(TransactionNotFoundError)
def handle_transaction_not_found(request: Request, exc: TransactionNotFoundError):
    return error_response(404, "TRANSACTION_NOT_FOUND", str(exc))
