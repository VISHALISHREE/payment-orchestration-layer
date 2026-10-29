import asyncio
import logging
from contextlib import asynccontextmanager

from app.db.session import SessionLocal
from app.services.webhook_queue import (
    claim_next_webhook,
    mark_webhook_failed,
    process_claimed_webhook,
)

from fastapi import FastAPI, Request

from app.api.analytics import router as analytics_router
from app.api.gateways import router as gateways_router
from app.api.payment_operations import router as payment_operations_router
from app.api.payments import router as payments_router
from app.api.reconciliation import router as reconciliation_router
from app.api.routing import router as routing_router
from app.api.webhooks import router as webhooks_router
from app.core.errors import error_response
from app.core.exceptions import AuthenticationError, InvalidStateTransitionException, TransactionNotFoundError

logger = logging.getLogger(__name__)


def process_one_queued_webhook() -> bool:
    """Claim and process one queued webhook.

    Returns True when an item was claimed, otherwise False.
    """
    with SessionLocal() as db:
        item = claim_next_webhook(db)

        if item is None:
            return False

        webhook_id = item.id

        try:
            process_claimed_webhook(db, webhook_id)
        except Exception:
            logger.exception(
                "Webhook processing failed for queue item %s",
                webhook_id,
            )

            try:
                mark_webhook_failed(
                    db,
                    webhook_id,
                    "Unexpected error during webhook processing.",
                )
            except Exception:
                logger.exception(
                    "Could not record failure for webhook queue item %s",
                    webhook_id,
                )

        return True


async def webhook_worker() -> None:
    """Poll PostgreSQL and process queued webhooks continuously."""
    while True:
        try:
            processed = await asyncio.to_thread(
                process_one_queued_webhook
            )

            if not processed:
                await asyncio.sleep(1)

        except asyncio.CancelledError:
            raise

        except Exception:
            logger.exception("Webhook worker iteration failed")
            await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start the webhook worker with the API and stop it on shutdown."""
    worker_task = asyncio.create_task(webhook_worker())
    logger.info("Webhook background worker started")

    try:
        yield
    finally:
        logger.info("Stopping webhook background worker")
        worker_task.cancel()

        try:
            await worker_task
        except asyncio.CancelledError:
            pass

    try:
        yield
    finally:
        worker_task.cancel()

        try:
            await worker_task
        except asyncio.CancelledError:
            pass

app = FastAPI(
    title="Payment Orchestration Layer",
    lifespan=lifespan,
    version="0.1.0",
    description=(
        "Multi-gateway payment orchestration back-end (PDF 493556A, ZeTheta "
        "internship project) -- intelligent gateway routing, a transaction "
        "state machine with a full audit trail, idempotency, webhook "
        "ingestion/deduplication, and reconciliation, across four mock "
        "gateways (Razorpay, Stripe, PayU, UPI). All endpoints except the "
        "four /webhooks/* receivers (which authenticate via per-gateway "
        "signature verification instead) require `Authorization: Bearer "
        "<api_key>`."
    ),
)
app.include_router(payments_router)
app.include_router(payment_operations_router)
app.include_router(webhooks_router)
app.include_router(reconciliation_router)
app.include_router(gateways_router)
app.include_router(routing_router)
app.include_router(analytics_router)


@app.get("/health")
@app.get("/api/v1/health")
def health_check():
    """PDF A7.1 item 23 asks for GET /api/v1/health specifically; the
    unprefixed /health is kept too since it's what docker-compose.yml's
    healthcheck and the existing README already document -- both paths are
    the same trivial liveness check, not two different behaviors.
    """
    return {"status": "ok"}


# Global exception handlers: translate internal exceptions into the PDF
# Section A7.2 standard error envelope rather than leaking a raw traceback
# or an ad-hoc shape. InvalidStateTransitionException/TransactionNotFoundError
# should be rare in normal operation (the payments route's own fixed
# CREATED -> ROUTE_SELECTED -> AUTH_INITIATED sequence should never produce
# an invalid transition) -- they exist as a safety net for bugs, not an
# expected code path. AuthenticationError, by contrast, is an expected,
# routine outcome (a missing/bad API key) handled the same way for
# consistency of error shape across the whole API.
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


@app.exception_handler(AuthenticationError)
def handle_authentication_error(request: Request, exc: AuthenticationError):
    return error_response(401, "UNAUTHORIZED", str(exc))
