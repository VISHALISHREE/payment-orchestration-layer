"""Capture, void, refund, and read-only payment endpoints -- PDF Section
A7.1, items 2, 4, 5, 6, 7, 8.

Shares app/api/payments.py's module-level service instances
(state_machine, idempotency_service, circuit_breaker) rather than
creating new ones, and its `_to_response` helper -- these services are
stateless (all state lives in the database), so sharing instances is
purely to avoid constructing duplicates, not a correctness requirement.

Every mutating operation here (capture/void/refund) follows the exact
same safety pattern established in payments.py: idempotency-key gated,
only CONFIRMED_SUCCESS/CONFIRMED_FAILURE ever resolve the idempotency key
or fire a state transition, every adapter call feeds the circuit breaker,
and a pending/ambiguous/unrecognized outcome always leaves the
transaction and idempotency key exactly where they were (safe to retry
via check_status()/reconciliation later, never silently advanced).

VOID_INITIATED has only ONE outgoing transition in the state machine
(-> VOIDED, per docs/state-machine.md) -- there is no "VOID_FAILED"
state. A confirmed void failure therefore behaves, state-machine-wise,
like a pending outcome (no transition fires, stays at VOID_INITIATED);
it's only distinguished from a genuinely pending outcome in how the
idempotency key is resolved (complete() for a confirmed failure, left
PROCESSING otherwise) -- both are clearly tagged via `outcome_category`
in the response either way.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.payments import _to_response, circuit_breaker, idempotency_service, state_machine
from app.core.auth import get_current_merchant
from app.core.errors import error_response
from app.core.exceptions import IdempotencyKeyConflictError, IdempotencyKeyInProgressError
from app.core.redaction import redact_gateway_response
from app.db.session import get_db
from app.gateways import MOCK_ADAPTERS, OutcomeCategory
from app.gateways.base import MockControl
from app.models.merchant import Merchant
from app.models.refund import Refund
from app.models.transaction import Transaction
from app.models.transaction_state_log import TransactionStateLog
from app.schemas.payment import (
    CaptureRequest,
    RefundRequest,
    RefundResponse,
    TimelineEntryResponse,
    VoidRequest,
)

router = APIRouter(prefix="/api/v1", tags=["payments"])


def _load_owned_transaction(
    db: Session, payment_id: uuid.UUID, current_merchant: Merchant
) -> Transaction | JSONResponse:
    """Loads a transaction and enforces merchant-level authorization in one
    place. A transaction owned by a DIFFERENT merchant returns the exact
    same 404 as a nonexistent one -- deliberately indistinguishable, so this
    API can never be used to probe which transaction IDs exist under
    another merchant's account (PDF A7.1 Day 11-12 authorization
    requirement; see app/core/auth.py's module docstring).
    """
    txn = db.get(Transaction, payment_id)
    if txn is None or txn.merchant_id != current_merchant.id:
        return error_response(404, "TRANSACTION_NOT_FOUND", f"No transaction found with id {payment_id}.")
    return txn


def _mock_from_headers(
    mock_response: str | None, mock_delay_ms: int, mock_gateway_down: bool
) -> MockControl:
    return MockControl(response=mock_response, delay_ms=mock_delay_ms, gateway_down=mock_gateway_down)


def _gateway_log(result) -> dict[str, Any]:
    return redact_gateway_response(
        {"category": result.category.value, "raw_provider_status": result.raw_provider_status}
    )


# ---------------------------------------------------------------------------
# Read-only endpoints
# ---------------------------------------------------------------------------


@router.get("/payments")
def find_payment_by_merchant_order_id(
    merchant_order_id: str,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
) -> JSONResponse:
    """GET /api/v1/payments?merchant_order_id={id} -- PDF A7.1 item 3.
    Scoped to the authenticated merchant: two different merchants may
    reuse the same merchant_order_id (it's merchant-chosen, not globally
    unique) without colliding, matching this project's merchant-scoped
    design everywhere else (idempotency keys, FS-13).
    """
    txn = db.execute(
        select(Transaction).where(
            Transaction.merchant_id == current_merchant.id,
            Transaction.merchant_order_id == merchant_order_id,
        )
    ).scalar_one_or_none()
    if txn is None:
        return error_response(
            404, "TRANSACTION_NOT_FOUND", f"No transaction found with merchant_order_id {merchant_order_id!r}."
        )
    response = _to_response(txn, None)
    return JSONResponse(status_code=200, content=response.model_dump(mode="json"))


@router.get("/payments/{payment_id}")
def get_payment(
    payment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
) -> JSONResponse:
    txn = _load_owned_transaction(db, payment_id, current_merchant)
    if isinstance(txn, JSONResponse):
        return txn
    response = _to_response(txn, None)
    return JSONResponse(status_code=200, content=response.model_dump(mode="json"))


@router.get("/payments/{payment_id}/timeline")
def get_payment_timeline(
    payment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
) -> JSONResponse:
    txn = _load_owned_transaction(db, payment_id, current_merchant)
    if isinstance(txn, JSONResponse):
        return txn
    logs = (
        db.execute(
            select(TransactionStateLog)
            .where(TransactionStateLog.transaction_id == payment_id)
            .order_by(TransactionStateLog.created_at)
        )
        .scalars()
        .all()
    )
    entries = [
        TimelineEntryResponse(
            id=log.id,
            from_state=log.from_state,
            to_state=log.to_state,
            event=log.event,
            gateway_reference=log.gateway_reference,
            created_at=log.created_at,
            created_by=log.created_by,
        ).model_dump(mode="json")
        for log in logs
    ]
    return JSONResponse(status_code=200, content=entries)


@router.get("/payments/{payment_id}/refunds")
def list_refunds(
    payment_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
) -> JSONResponse:
    txn = _load_owned_transaction(db, payment_id, current_merchant)
    if isinstance(txn, JSONResponse):
        return txn
    refunds = (
        db.execute(select(Refund).where(Refund.transaction_id == payment_id).order_by(Refund.created_at))
        .scalars()
        .all()
    )
    entries = [
        RefundResponse(
            id=r.id, transaction_id=r.transaction_id, amount_paise=r.amount_paise, state=r.state,
            reason=r.reason, gateway_refund_id=r.gateway_refund_id, created_at=r.created_at,
            updated_at=r.updated_at,
        ).model_dump(mode="json")
        for r in refunds
    ]
    return JSONResponse(status_code=200, content=entries)


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


@router.post("/payments/{payment_id}/capture")
def capture_payment(
    payment_id: uuid.UUID,
    body: CaptureRequest,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    mock_response: str | None = Header(None, alias="X-Mock-Response"),
    mock_delay_ms: int = Header(0, alias="X-Mock-Delay-Ms"),
    mock_gateway_down: bool = Header(False, alias="X-Mock-Gateway-Down"),
) -> JSONResponse:
    mock = _mock_from_headers(mock_response, mock_delay_ms, mock_gateway_down)

    txn = _load_owned_transaction(db, payment_id, current_merchant)
    if isinstance(txn, JSONResponse):
        return txn

    # Idempotency check happens BEFORE state/amount validation -- a cached
    # replay must return the ORIGINAL result regardless of the
    # transaction's CURRENT state (which has typically already moved on,
    # e.g. to CAPTURED, by the time a retry arrives). Hashing the raw
    # `body.amount_paise` (possibly None = "remaining") rather than a
    # server-resolved amount, since the hash must reflect what the client
    # asked for, not a value computed from state that could itself change.
    try:
        idem_result = idempotency_service.begin(
            db, txn.merchant_id, idempotency_key,
            {"operation": "capture", "transaction_id": str(payment_id), "amount_paise": body.amount_paise},
        )
    except IdempotencyKeyInProgressError:
        return error_response(409, "IDEMPOTENCY_KEY_IN_PROGRESS", "A request with this idempotency key is already being processed.")
    except IdempotencyKeyConflictError:
        return error_response(409, "IDEMPOTENCY_KEY_CONFLICT", "This idempotency key was already used with different request data.")
    if idem_result.outcome == "cached":
        return JSONResponse(status_code=idem_result.response_code, content=idem_result.response_body)

    # From here on this is a genuinely new attempt -- any failure below
    # must resolve the idempotency key (fail(): WE know for certain
    # nothing was attempted at the gateway yet) rather than leave it
    # stuck PROCESSING.
    if txn.state not in ("AUTHORISED", "PARTIALLY_CAPTURED"):
        idempotency_service.fail(db, txn.merchant_id, idempotency_key, response_code=409)
        return error_response(
            409, "INVALID_OPERATION_FOR_STATE",
            f"Cannot capture a transaction in state '{txn.state}'.",
            details={"current_state": txn.state, "valid_states": ["AUTHORISED", "PARTIALLY_CAPTURED"]},
        )

    already_captured = txn.captured_amount_paise or 0
    remaining = txn.amount_paise - already_captured
    capture_amount = body.amount_paise if body.amount_paise is not None else remaining
    if capture_amount > remaining:
        idempotency_service.fail(db, txn.merchant_id, idempotency_key, response_code=422)
        return error_response(
            422, "CAPTURE_AMOUNT_EXCEEDS_REMAINING",
            f"Requested capture amount {capture_amount} exceeds remaining authorized amount {remaining}.",
            details={"requested": capture_amount, "remaining": remaining},
        )

    txn = state_machine.transition(db, txn.id, "CAPTURE_INITIATED", created_by="api")

    adapter = MOCK_ADAPTERS[txn.gateway]()
    result = adapter.capture(txn.gateway_reference, capture_amount, mock)

    if result.category in (OutcomeCategory.CONFIRMED_SUCCESS, OutcomeCategory.CONFIRMED_FAILURE):
        circuit_breaker.record_success(db, txn.gateway, payment_method=txn.payment_method)
    else:
        circuit_breaker.record_failure(db, txn.gateway, payment_method=txn.payment_method)

    gateway_response_log = _gateway_log(result)

    if result.category == OutcomeCategory.CONFIRMED_SUCCESS:
        new_total = already_captured + capture_amount
        txn.captured_amount_paise = new_total
        event = "CAPTURED" if new_total >= txn.amount_paise else "PARTIALLY_CAPTURED"
        txn = state_machine.transition(
            db, txn.id, event,
            gateway_reference=result.gateway_reference or txn.gateway_reference,
            gateway_response=gateway_response_log, created_by=f"gateway:{txn.gateway}",
        )
        response = _to_response(txn, result.category.value)
        response_dict = response.model_dump(mode="json")  # computed once, reused -- see docs/performance-diagnosis-p95.md
        idempotency_service.complete(db, txn.merchant_id, idempotency_key, response_code=200, response_body=response_dict)
        return JSONResponse(status_code=200, content=response_dict)

    if result.category == OutcomeCategory.CONFIRMED_FAILURE:
        txn = state_machine.transition(
            db, txn.id, "CAPTURE_FAILED",
            gateway_reference=result.gateway_reference or txn.gateway_reference,
            gateway_response=gateway_response_log, created_by=f"gateway:{txn.gateway}",
        )
        response = _to_response(txn, result.category.value)
        response_dict = response.model_dump(mode="json")
        idempotency_service.complete(db, txn.merchant_id, idempotency_key, response_code=200, response_body=response_dict)
        return JSONResponse(status_code=200, content=response_dict)

    txn = state_machine.log_non_transition_event(
        db, txn.id, f"GATEWAY_OUTCOME_{result.category.value.upper()}",
        gateway_reference=result.gateway_reference, gateway_response=gateway_response_log,
        created_by=f"gateway:{txn.gateway}",
    )
    response = _to_response(txn, result.category.value)
    return JSONResponse(status_code=202, content=response.model_dump(mode="json"))


# ---------------------------------------------------------------------------
# Void
# ---------------------------------------------------------------------------


@router.post("/payments/{payment_id}/void")
def void_payment(
    payment_id: uuid.UUID,
    body: VoidRequest,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    mock_response: str | None = Header(None, alias="X-Mock-Response"),
    mock_delay_ms: int = Header(0, alias="X-Mock-Delay-Ms"),
    mock_gateway_down: bool = Header(False, alias="X-Mock-Gateway-Down"),
) -> JSONResponse:
    mock = _mock_from_headers(mock_response, mock_delay_ms, mock_gateway_down)

    txn = _load_owned_transaction(db, payment_id, current_merchant)
    if isinstance(txn, JSONResponse):
        return txn

    try:
        idem_result = idempotency_service.begin(
            db, txn.merchant_id, idempotency_key,
            {"operation": "void", "transaction_id": str(payment_id), "reason": body.reason},
        )
    except IdempotencyKeyInProgressError:
        return error_response(409, "IDEMPOTENCY_KEY_IN_PROGRESS", "A request with this idempotency key is already being processed.")
    except IdempotencyKeyConflictError:
        return error_response(409, "IDEMPOTENCY_KEY_CONFLICT", "This idempotency key was already used with different request data.")
    if idem_result.outcome == "cached":
        return JSONResponse(status_code=idem_result.response_code, content=idem_result.response_body)

    if txn.state not in ("AUTHORISED", "CAPTURE_FAILED"):
        idempotency_service.fail(db, txn.merchant_id, idempotency_key, response_code=409)
        return error_response(
            409, "INVALID_OPERATION_FOR_STATE",
            f"Cannot void a transaction in state '{txn.state}'.",
            details={"current_state": txn.state, "valid_states": ["AUTHORISED", "CAPTURE_FAILED"]},
        )

    txn = state_machine.transition(db, txn.id, "VOID_INITIATED", created_by="api")

    adapter = MOCK_ADAPTERS[txn.gateway]()
    result = adapter.void(txn.gateway_reference, mock)

    if result.category in (OutcomeCategory.CONFIRMED_SUCCESS, OutcomeCategory.CONFIRMED_FAILURE):
        circuit_breaker.record_success(db, txn.gateway, payment_method=txn.payment_method)
    else:
        circuit_breaker.record_failure(db, txn.gateway, payment_method=txn.payment_method)

    gateway_response_log = _gateway_log(result)

    if result.category == OutcomeCategory.CONFIRMED_SUCCESS:
        txn = state_machine.transition(
            db, txn.id, "VOIDED",
            gateway_reference=result.gateway_reference or txn.gateway_reference,
            gateway_response=gateway_response_log, created_by=f"gateway:{txn.gateway}",
        )
        response = _to_response(txn, result.category.value)
        response_dict = response.model_dump(mode="json")
        idempotency_service.complete(db, txn.merchant_id, idempotency_key, response_code=200, response_body=response_dict)
        return JSONResponse(status_code=200, content=response_dict)

    # No VOID_FAILED state exists -- see module docstring. Stays at
    # VOID_INITIATED either way; only the idempotency resolution differs.
    txn = state_machine.log_non_transition_event(
        db, txn.id, f"GATEWAY_OUTCOME_{result.category.value.upper()}",
        gateway_reference=result.gateway_reference, gateway_response=gateway_response_log,
        created_by=f"gateway:{txn.gateway}",
    )
    response = _to_response(txn, result.category.value)
    response_dict = response.model_dump(mode="json")
    if result.category == OutcomeCategory.CONFIRMED_FAILURE:
        idempotency_service.complete(db, txn.merchant_id, idempotency_key, response_code=200, response_body=response_dict)
        return JSONResponse(status_code=200, content=response_dict)
    return JSONResponse(status_code=202, content=response_dict)


# ---------------------------------------------------------------------------
# Refund
# ---------------------------------------------------------------------------


@router.post("/payments/{payment_id}/refund")
def refund_payment(
    payment_id: uuid.UUID,
    body: RefundRequest,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    mock_response: str | None = Header(None, alias="X-Mock-Response"),
    mock_delay_ms: int = Header(0, alias="X-Mock-Delay-Ms"),
    mock_gateway_down: bool = Header(False, alias="X-Mock-Gateway-Down"),
) -> JSONResponse:
    mock = _mock_from_headers(mock_response, mock_delay_ms, mock_gateway_down)

    txn = _load_owned_transaction(db, payment_id, current_merchant)
    if isinstance(txn, JSONResponse):
        return txn

    # Idempotency check first (see capture_payment's comment for why) --
    # hashes the raw requested amount_paise (possibly None), not a
    # server-resolved "remaining" value that depends on current state.
    try:
        idem_result = idempotency_service.begin(
            db, txn.merchant_id, idempotency_key,
            {"operation": "refund", "transaction_id": str(payment_id), "amount_paise": body.amount_paise, "reason": body.reason},
        )
    except IdempotencyKeyInProgressError:
        return error_response(409, "IDEMPOTENCY_KEY_IN_PROGRESS", "A request with this idempotency key is already being processed.")
    except IdempotencyKeyConflictError:
        return error_response(409, "IDEMPOTENCY_KEY_CONFLICT", "This idempotency key was already used with different request data.")
    if idem_result.outcome == "cached":
        return JSONResponse(status_code=idem_result.response_code, content=idem_result.response_body)

    # SETTLED -> REFUND_INITIATED is explicitly required by FS-08.
    if txn.state not in ("CAPTURED", "PARTIALLY_CAPTURED", "SETTLED"):
        idempotency_service.fail(db, txn.merchant_id, idempotency_key, response_code=409)
        return error_response(
            409, "INVALID_OPERATION_FOR_STATE",
            f"Cannot refund a transaction in state '{txn.state}'.",
            details={"current_state": txn.state, "valid_states": ["CAPTURED", "PARTIALLY_CAPTURED", "SETTLED"]},
        )

    captured = txn.captured_amount_paise or 0
    already_refunded = db.execute(
        select(func.coalesce(func.sum(Refund.amount_paise), 0)).where(
            Refund.transaction_id == txn.id, Refund.state == "REFUNDED"
        )
    ).scalar_one()
    remaining_refundable = captured - already_refunded
    refund_amount = body.amount_paise if body.amount_paise is not None else remaining_refundable
    if refund_amount > remaining_refundable:
        idempotency_service.fail(db, txn.merchant_id, idempotency_key, response_code=422)
        return error_response(
            422, "REFUND_AMOUNT_EXCEEDS_REMAINING",
            f"Requested refund amount {refund_amount} exceeds remaining refundable amount {remaining_refundable}.",
            details={"requested": refund_amount, "remaining_refundable": remaining_refundable},
        )

    refund_row = Refund(
        transaction_id=txn.id, amount_paise=refund_amount, state="REFUND_INITIATED", reason=body.reason
    )
    db.add(refund_row)
    db.flush()

    txn = state_machine.transition(db, txn.id, "REFUND_INITIATED", created_by="api")

    adapter = MOCK_ADAPTERS[txn.gateway]()
    result = adapter.refund(txn.gateway_reference, refund_amount, mock)

    if result.category in (OutcomeCategory.CONFIRMED_SUCCESS, OutcomeCategory.CONFIRMED_FAILURE):
        circuit_breaker.record_success(db, txn.gateway, payment_method=txn.payment_method)
    else:
        circuit_breaker.record_failure(db, txn.gateway, payment_method=txn.payment_method)

    gateway_response_log = _gateway_log(result)

    def _refund_response(category: str | None) -> RefundResponse:
        return RefundResponse(
            id=refund_row.id, transaction_id=txn.id, amount_paise=refund_row.amount_paise,
            state=refund_row.state, reason=refund_row.reason, gateway_refund_id=refund_row.gateway_refund_id,
            outcome_category=category, created_at=refund_row.created_at, updated_at=refund_row.updated_at,
        )

    if result.category == OutcomeCategory.CONFIRMED_SUCCESS:
        # This specific refund attempt fully succeeded for the amount it
        # requested -- the row's own state is always REFUNDED on success
        # (our mock refund() is atomic: full success or not). Whether the
        # PARENT transaction is now fully or only partially refunded
        # depends on the cumulative total across all refund attempts.
        refund_row.state = "REFUNDED"
        refund_row.gateway_refund_id = result.gateway_reference
        cumulative = already_refunded + refund_amount
        event = "REFUNDED" if cumulative >= captured else "PARTIALLY_REFUNDED"
        txn = state_machine.transition(
            db, txn.id, event,
            gateway_reference=result.gateway_reference or txn.gateway_reference,
            gateway_response=gateway_response_log, created_by=f"gateway:{txn.gateway}",
        )
        db.flush()
        response = _refund_response(result.category.value)
        response_dict = response.model_dump(mode="json")
        idempotency_service.complete(db, txn.merchant_id, idempotency_key, response_code=201, response_body=response_dict)
        return JSONResponse(status_code=201, content=response_dict)

    if result.category == OutcomeCategory.CONFIRMED_FAILURE:
        refund_row.state = "REFUND_FAILED"
        txn = state_machine.transition(
            db, txn.id, "REFUND_FAILED",
            gateway_reference=result.gateway_reference or txn.gateway_reference,
            gateway_response=gateway_response_log, created_by=f"gateway:{txn.gateway}",
        )
        db.flush()
        response = _refund_response(result.category.value)
        response_dict = response.model_dump(mode="json")
        idempotency_service.complete(db, txn.merchant_id, idempotency_key, response_code=201, response_body=response_dict)
        return JSONResponse(status_code=201, content=response_dict)

    # Pending/ambiguous/unrecognized: refund_row stays REFUND_INITIATED,
    # transaction stays REFUND_INITIATED -- idempotency key left PROCESSING.
    txn = state_machine.log_non_transition_event(
        db, txn.id, f"GATEWAY_OUTCOME_{result.category.value.upper()}",
        gateway_reference=result.gateway_reference, gateway_response=gateway_response_log,
        created_by=f"gateway:{txn.gateway}",
    )
    response = _refund_response(result.category.value)
    return JSONResponse(status_code=202, content=response.model_dump(mode="json"))
