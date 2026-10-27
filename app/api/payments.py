"""POST /api/v1/payments -- payment creation.

Sequencing, and why it's safe (see docs/payment-outcome-design-proposal.md
and the approved implementation plan for the full reasoning):

1. Insert the Transaction row (CREATED), flush (not yet committed).
2. transition() -> ROUTE_SELECTED  -- commits.
3. transition() -> AUTH_INITIATED  -- commits. This is durable BEFORE the
   adapter is ever called: a crash at any point after this can never
   produce "we called a gateway with zero record of trying," which is
   exactly what the non-negotiable payment-safety rules require.
4. Call the selected mock adapter. This is the only "external" call.
5. Map the result:
     CONFIRMED_SUCCESS / CONFIRMED_FAILURE -> fire the matching state
       machine event, THEN resolve idempotency (complete() for both --
       see note on CONFIRMED_FAILURE below). Never the other order.
     PENDING_OR_PROCESSING / AMBIGUOUS_OR_UNKNOWN /
       UNRECOGNIZED_PROVIDER_RESPONSE -> fire NO event (stays
       AUTH_INITIATED) and touch NEITHER complete() nor fail() (key stays
       PROCESSING). This is the mechanism -- not a separate check -- that
       prevents a second payment-creation attempt after a timeout: any
       retry with the same key while PROCESSING hits
       IdempotencyKeyInProgressError (409) before any gateway call is
       even considered.

CONFIRMED_FAILURE resolves idempotency via complete(), not fail():
fail() means "safe to retry with this same key" (IdempotencyService
reclaims it). A clean gateway decline is a known, terminal, cacheable
result for idempotency purposes -- retrying the underlying payment is a
business decision for the (future) routing/retry layer, acting on a NEW
transaction attempt (new merchant_order_id, new idempotency key), not a
blind reclaim of this one. fail() is reserved for cases where WE don't
know whether the work happened (an unhandled exception here, e.g.), which
this handler avoids ever reaching for a classified gateway outcome.

Phase 4 addition -- gateway selection: `body.gateway` is now optional. If
given, it's honored directly (no routing). If omitted, GatewayRouter
(app/services/router.py) selects one BEFORE any state transition fires --
if NO gateway is available at all (NoAvailableGatewayError: every
candidate disabled, circuit-open, or unsupported for this payment
method), nothing was ever attempted at any gateway, so this is treated as
a case WE are certain about (unlike a gateway timeout): the idempotency
key is resolved via fail() (safe to retry once circumstances change, e.g.
a circuit recovers), not left stuck PROCESSING forever, and the
transaction stays at CREATED (never transitions) with the attempt logged
via log_non_transition_event().

Phase 4 addition -- circuit breaker: every actual adapter call's outcome
feeds CircuitBreakerService, per the non-negotiable rule that an open
circuit must never be read as evidence a specific payment failed:
CONFIRMED_SUCCESS and CONFIRMED_FAILURE both call record_success() (the
gateway answered coherently, whichever way) -- only PENDING/AMBIGUOUS/
UNRECOGNIZED call record_failure() (the gateway did NOT give a clean
answer). A clean decline never counts against a gateway's health.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.auth import get_current_merchant
from app.core.errors import error_response
from app.core.exceptions import IdempotencyKeyConflictError, IdempotencyKeyInProgressError
from app.core.redaction import redact_gateway_response
from app.db.session import get_db
from app.gateways import MOCK_ADAPTERS, OutcomeCategory
from app.gateways.base import MockControl
from app.gateways.base import PaymentRequest as GatewayPaymentRequest
from app.models.merchant import Merchant
from app.models.transaction import Transaction
from app.schemas.payment import PaymentCreateRequest, PaymentResponse
from app.services.circuit_breaker import CircuitBreakerService
from app.services.idempotency import IdempotencyService
from app.services.router import GatewayRouter, NoAvailableGatewayError
from app.services.state_machine import TransactionStateMachine

router = APIRouter(prefix="/api/v1", tags=["payments"])

state_machine = TransactionStateMachine()
idempotency_service = IdempotencyService()
circuit_breaker = CircuitBreakerService()
gateway_router = GatewayRouter(circuit_breaker)


def _business_request_data(body: PaymentCreateRequest) -> dict[str, Any]:
    """Only the fields defining the request's business identity --
    deliberately excludes mock-control headers, which are test-harness
    scaffolding, not part of the payment intent (see
    app/services/idempotency.py's own docstring contract on this point).
    """
    return {
        "merchant_order_id": body.merchant_order_id,
        "amount_paise": body.amount_paise,
        "currency": body.currency,
        "payment_method": body.payment_method,
        "gateway": body.gateway,
    }


def _to_response(txn: Transaction, outcome_category: str | None) -> PaymentResponse:
    return PaymentResponse(
        id=txn.id,
        merchant_order_id=txn.merchant_order_id,
        amount_paise=txn.amount_paise,
        captured_amount_paise=txn.captured_amount_paise,
        currency=txn.currency,
        state=txn.state,
        gateway=txn.gateway,
        gateway_reference=txn.gateway_reference,
        outcome_category=outcome_category,
        created_at=txn.created_at,
        updated_at=txn.updated_at,
    )


@router.post("/payments")
def create_payment(
    body: PaymentCreateRequest,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    mock_response: str | None = Header(None, alias="X-Mock-Response"),
    mock_delay_ms: int = Header(0, alias="X-Mock-Delay-Ms"),
    mock_gateway_down: bool = Header(False, alias="X-Mock-Gateway-Down"),
) -> JSONResponse:
    mock = MockControl(response=mock_response, delay_ms=mock_delay_ms, gateway_down=mock_gateway_down)

    try:
        idem_result = idempotency_service.begin(
            db, current_merchant.id, idempotency_key, _business_request_data(body)
        )
    except IdempotencyKeyInProgressError:
        return error_response(
            409,
            "IDEMPOTENCY_KEY_IN_PROGRESS",
            "A request with this idempotency key is already being processed.",
        )
    except IdempotencyKeyConflictError:
        return error_response(
            409,
            "IDEMPOTENCY_KEY_CONFLICT",
            "This idempotency key was already used with different request data.",
        )

    if idem_result.outcome == "cached":
        # Exact replay -- no new transaction, no new gateway call.
        return JSONResponse(status_code=idem_result.response_code, content=idem_result.response_body)

    txn = Transaction(
        merchant_id=current_merchant.id,
        merchant_order_id=body.merchant_order_id,
        amount_paise=body.amount_paise,
        currency=body.currency,
        payment_method=body.payment_method,
        state="CREATED",
    )
    db.add(txn)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        # Idempotency key is left PROCESSING: this is a client-side bug
        # (merchant_order_id reused under a different idempotency key),
        # not a gateway outcome -- neither complete() nor fail() applies.
        return error_response(
            409,
            "DUPLICATE_MERCHANT_ORDER_ID",
            "A transaction for this merchant_order_id already exists.",
            details={"merchant_order_id": body.merchant_order_id},
        )

    if body.gateway is not None:
        selected_gateway = body.gateway
        routing_metadata = {"selected_gateway": selected_gateway, "selection_method": "explicit"}
    else:
        try:
            winning_score = gateway_router.select(db, txn.id, payment_method=body.payment_method)
        except NoAvailableGatewayError as exc:
            # Nothing was ever attempted at any gateway. The Transaction
            # row inserted above was only flushed, never committed -- roll
            # it back so no orphaned CREATED-state row (and no dangling
            # merchant_order_id uniqueness conflict for a future retry) is
            # left behind. A bug found via testing: log_non_transition_event()
            # commits internally, which would otherwise durably persist
            # this uncommitted row the moment it's called -- so it must
            # NOT be called here; there is nothing durable to log against
            # once we're rolling the attempt back entirely.
            # WE are certain no charge occurred (unlike an ambiguous
            # gateway outcome), so fail() (safe-to-retry) is correct for
            # the idempotency key.
            db.rollback()
            idempotency_service.fail(db, current_merchant.id, idempotency_key, response_code=503)
            return error_response(503, "NO_AVAILABLE_GATEWAY", str(exc))
        selected_gateway = winning_score.gateway
        routing_metadata = {
            "selected_gateway": selected_gateway,
            "selection_method": "routed",
            "score": float(winning_score.score),
        }

    txn.gateway = selected_gateway

    state_machine.transition(db, txn.id, "ROUTE_SELECTED", metadata=routing_metadata, created_by="api")
    state_machine.transition(db, txn.id, "AUTH_INITIATED", created_by="api")

    adapter = MOCK_ADAPTERS[selected_gateway]()
    gateway_request = GatewayPaymentRequest(
        merchant_reference=txn.merchant_order_id,
        amount_paise=txn.amount_paise,
        currency=txn.currency,
        payment_method=txn.payment_method,
        mock=mock,
    )
    result = adapter.authorize(gateway_request)

    # Circuit breaker: only ever reflects whether the GATEWAY answered
    # coherently, never whether THIS payment was approved -- see module
    # docstring and app/services/circuit_breaker.py.
    if result.category in (OutcomeCategory.CONFIRMED_SUCCESS, OutcomeCategory.CONFIRMED_FAILURE):
        circuit_breaker.record_success(db, selected_gateway, payment_method=body.payment_method)
    else:
        circuit_breaker.record_failure(db, selected_gateway, payment_method=body.payment_method)

    gateway_response_log = redact_gateway_response({
        "category": result.category.value,
        "raw_provider_status": result.raw_provider_status,
    })

    if result.category == OutcomeCategory.CONFIRMED_SUCCESS:
        # TransactionStateMachine.transition() only writes gateway_reference
        # into the audit log, not onto the transactions row itself -- set it
        # explicitly here (same pattern as txn.gateway above) so it's
        # committed together with the state change below.
        txn.gateway_reference = result.gateway_reference
        txn = state_machine.transition(
            db,
            txn.id,
            "AUTHORISED",
            gateway_reference=result.gateway_reference,
            gateway_response=gateway_response_log,
            created_by=f"gateway:{selected_gateway}",
        )
        response = _to_response(txn, result.category.value)
        idempotency_service.complete(
            db, current_merchant.id, idempotency_key, response_code=201,
            response_body=response.model_dump(mode="json"),
        )
        return JSONResponse(status_code=201, content=response.model_dump(mode="json"))

    if result.category == OutcomeCategory.CONFIRMED_FAILURE:
        txn.gateway_reference = result.gateway_reference
        txn = state_machine.transition(
            db,
            txn.id,
            "AUTH_FAILED",
            gateway_reference=result.gateway_reference,
            gateway_response=gateway_response_log,
            created_by=f"gateway:{selected_gateway}",
        )
        response = _to_response(txn, result.category.value)
        idempotency_service.complete(
            db, current_merchant.id, idempotency_key, response_code=201,
            response_body=response.model_dump(mode="json"),
        )
        return JSONResponse(status_code=201, content=response.model_dump(mode="json"))

    # PENDING_OR_PROCESSING / AMBIGUOUS_OR_UNKNOWN / UNRECOGNIZED_PROVIDER_RESPONSE:
    # no state transition, no idempotency resolution. Transaction stays
    # AUTH_INITIATED; idempotency key stays PROCESSING. Still recorded in
    # the audit trail (Phase 3) as a non-transitioning event, so "we
    # called the gateway and learned nothing confirmed" is traceable too.
    txn = state_machine.log_non_transition_event(
        db,
        txn.id,
        f"GATEWAY_OUTCOME_{result.category.value.upper()}",
        gateway_reference=result.gateway_reference,
        gateway_response=gateway_response_log,
        created_by=f"gateway:{selected_gateway}",
    )
    response = _to_response(txn, result.category.value)
    return JSONResponse(status_code=202, content=response.model_dump(mode="json"))
