"""POST /api/v1/reconciliation/trigger, GET /api/v1/reconciliation/reports/{run_id}
-- PDF Section A7.1 items 19-20.

`X-Mock-Response` on the trigger request controls what EVERY stale
transaction's check_status() call simulates for this run (a manual-test
convenience) -- defaults to "success" if omitted, since the common real
case for a status check succeeding is that the gateway answers (what it
says may still be success or decline; "success" here means the STATUS
CHECK itself got an answer, which the adapter layer then classifies as
CONFIRMED_SUCCESS/CONFIRMED_FAILURE/etc. same as any other adapter call).
Per-transaction overrides are not exposed via this endpoint (only via the
service directly, used in tests) -- a reasonable scope limit for manual
triggering.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth import get_current_merchant
from app.core.errors import error_response
from app.db.session import get_db
from app.gateways.base import MockControl
from app.models.merchant import Merchant
from app.models.reconciliation_log import ReconciliationLog
from app.services.reconciliation import ReconciliationEngine

router = APIRouter(prefix="/api/v1/reconciliation", tags=["reconciliation"])

reconciliation_engine = ReconciliationEngine()


@router.post("/trigger")
def trigger_reconciliation(
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
    mock_response: str | None = Header(None, alias="X-Mock-Response"),
    mock_delay_ms: int = Header(0, alias="X-Mock-Delay-Ms"),
    mock_gateway_down: bool = Header(False, alias="X-Mock-Gateway-Down"),
) -> JSONResponse:
    mock = MockControl(response=mock_response or "success", delay_ms=mock_delay_ms, gateway_down=mock_gateway_down)
    result = reconciliation_engine.run(db, default_mock=mock)
    return JSONResponse(
        status_code=200,
        content={
            "run_id": str(result.run_id),
            "examined": result.examined,
            "resolved": result.resolved,
            "escalated": result.escalated,
            "anomalies": result.anomalies,
            "transaction_ids": [str(t) for t in result.transaction_ids],
        },
    )


@router.get("/reports/{run_id}")
def get_reconciliation_report(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
) -> JSONResponse:
    rows = (
        db.execute(
            select(ReconciliationLog)
            .where(ReconciliationLog.run_id == run_id)
            .order_by(ReconciliationLog.created_at)
        )
        .scalars()
        .all()
    )
    if not rows:
        return error_response(404, "RECONCILIATION_RUN_NOT_FOUND", f"No reconciliation run found with id {run_id}.")

    entries = [
        {
            "id": str(r.id),
            "transaction_id": str(r.transaction_id) if r.transaction_id else None,
            "internal_state": r.internal_state,
            "gateway_state": r.gateway_state,
            "discrepancy_type": r.discrepancy_type,
            "resolution": r.resolution,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]
    return JSONResponse(status_code=200, content={"run_id": str(run_id), "entries": entries})
