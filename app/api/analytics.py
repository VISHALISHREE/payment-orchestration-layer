"""Analytics endpoints -- PDF Section A7.1 items 21-22 (GET
/api/v1/analytics/success-rate, GET /api/v1/analytics/volume).

Both are computed live from real tables (gateway_health_metrics,
transactions) -- not hardcoded or simulated numbers. Platform-wide (not
merchant-scoped): success-rate is a per-gateway operational signal, and
volume intentionally reports across ALL merchants, matching the PDF's own
framing of these as PayFlow-Commerce-wide operational dashboards, not a
per-merchant billing report.
"""

from __future__ import annotations

import datetime

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.auth import get_current_merchant
from app.db.session import get_db
from app.models.gateway_config import GatewayConfig
from app.models.merchant import Merchant
from app.models.transaction import Transaction
from app.services.circuit_breaker import CircuitBreakerService

router = APIRouter(prefix="/api/v1/analytics", tags=["analytics"])
circuit_breaker = CircuitBreakerService()


@router.get("/success-rate")
def success_rate(
    db: Session = Depends(get_db), current_merchant: Merchant = Depends(get_current_merchant)
) -> JSONResponse:
    """Per-gateway success rate from each gateway's latest (aggregate,
    all-payment-method) gateway_health_metrics row -- the same
    success_count/failure_count window CircuitBreakerService and
    GatewayRouter already use, so this reports the exact numbers actually
    driving routing decisions, not a separately-computed figure that could
    drift from them.
    """
    gateways = db.execute(select(GatewayConfig.gateway).order_by(GatewayConfig.gateway)).scalars().all()
    results = []
    for gateway in gateways:
        row = circuit_breaker.get_latest_metrics(db, gateway)
        total = (row.success_count + row.failure_count) if row else 0
        results.append(
            {
                "gateway": gateway,
                "success_count": row.success_count if row else 0,
                "failure_count": row.failure_count if row else 0,
                "success_rate": (row.success_count / total) if total > 0 else None,
                "circuit_state": row.circuit_state if row else "CLOSED",
            }
        )
    return JSONResponse(status_code=200, content=results)


@router.get("/volume")
def volume(
    since: datetime.datetime | None = Query(default=None),
    until: datetime.datetime | None = Query(default=None),
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
) -> JSONResponse:
    """Transaction volume, platform-wide, optionally bounded by
    [since, until) on `transactions.created_at`. Breaks down by gateway and
    by state, plus a total count -- a plain COUNT(*)/GROUP BY, not a
    simulated/estimated figure.
    """
    filters = []
    if since is not None:
        filters.append(Transaction.created_at >= since)
    if until is not None:
        filters.append(Transaction.created_at < until)

    total = db.execute(select(func.count()).select_from(Transaction).where(*filters)).scalar_one()

    by_gateway_rows = db.execute(
        select(Transaction.gateway, func.count())
        .where(*filters)
        .group_by(Transaction.gateway)
    ).all()
    by_state_rows = db.execute(
        select(Transaction.state, func.count())
        .where(*filters)
        .group_by(Transaction.state)
    ).all()

    return JSONResponse(
        status_code=200,
        content={
            "total": total,
            "since": since.isoformat() if since else None,
            "until": until.isoformat() if until else None,
            "by_gateway": {(g or "unassigned"): c for g, c in by_gateway_rows},
            "by_state": {s: c for s, c in by_state_rows},
        },
    )
