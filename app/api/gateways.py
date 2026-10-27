"""Gateway configuration and health/metrics endpoints -- PDF Section A7.1
items 13-16 (GET /gateways, GET /gateways/{name}/health,
GET /gateways/{name}/metrics, PUT /gateways/{name}/config).

All four require a valid API key (any authenticated merchant) -- these are
platform-wide operational endpoints, not merchant-owned resources, so
there is no per-merchant ownership check here the way there is for
transactions in app/api/payment_operations.py. See
docs/adr/ADR-003-api-key-authentication.md's "Known limitations" section
for the honest limitation this implies: this project has no separate
admin/merchant role distinction, so any valid merchant API key can read
gateway health and change gateway/routing configuration. Restricting
these to a distinct "admin" credential would require a role system this
project doesn't have -- flagged rather than silently assumed away.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth import get_current_merchant
from app.core.errors import error_response
from app.db.session import get_db
from app.models.gateway_config import GatewayConfig
from app.models.merchant import Merchant
from app.services.circuit_breaker import CircuitBreakerService

router = APIRouter(prefix="/api/v1/gateways", tags=["gateways"])
circuit_breaker = CircuitBreakerService()


class GatewayConfigUpdate(BaseModel):
    enabled: bool | None = None
    supported_payment_methods: list[str] | None = None
    cost_percent: float | None = Field(default=None, ge=0)
    cost_fixed_paise: int | None = Field(default=None, ge=0)
    circuit_breaker_failure_threshold: int | None = Field(default=None, gt=0)
    circuit_breaker_timeout_seconds: int | None = Field(default=None, gt=0)
    circuit_breaker_half_open_test_count: int | None = Field(default=None, gt=0)


def _config_to_dict(c: GatewayConfig) -> dict[str, Any]:
    return {
        "gateway": c.gateway,
        "display_name": c.display_name,
        "enabled": c.enabled,
        "supported_payment_methods": c.supported_payment_methods,
        "cost_percent": float(c.cost_percent) if c.cost_percent is not None else None,
        "cost_fixed_paise": c.cost_fixed_paise,
        "circuit_breaker_failure_threshold": c.circuit_breaker_failure_threshold,
        "circuit_breaker_timeout_seconds": c.circuit_breaker_timeout_seconds,
        "circuit_breaker_half_open_test_count": c.circuit_breaker_half_open_test_count,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


@router.get("")
def list_gateways(
    db: Session = Depends(get_db), current_merchant: Merchant = Depends(get_current_merchant)
) -> JSONResponse:
    configs = db.execute(select(GatewayConfig).order_by(GatewayConfig.gateway)).scalars().all()
    return JSONResponse(status_code=200, content=[_config_to_dict(c) for c in configs])


@router.get("/{name}/health")
def gateway_health(
    name: str,
    payment_method: str | None = None,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
) -> JSONResponse:
    config = db.get(GatewayConfig, name)
    if config is None:
        return error_response(404, "GATEWAY_NOT_FOUND", f"No gateway configured with name {name!r}.")
    state = circuit_breaker.get_state(db, name, payment_method)
    return JSONResponse(
        status_code=200,
        content={
            "gateway": name,
            "payment_method": payment_method,
            "circuit_state": state.state,
            "consecutive_failures": state.consecutive_failures,
            "opened_at": state.opened_at.isoformat() if state.opened_at else None,
            "enabled": config.enabled,
        },
    )


@router.get("/{name}/metrics")
def gateway_metrics(
    name: str,
    payment_method: str | None = None,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
) -> JSONResponse:
    config = db.get(GatewayConfig, name)
    if config is None:
        return error_response(404, "GATEWAY_NOT_FOUND", f"No gateway configured with name {name!r}.")
    row = circuit_breaker.get_latest_metrics(db, name, payment_method)
    if row is None:
        return JSONResponse(
            status_code=200,
            content={
                "gateway": name, "payment_method": payment_method,
                "success_count": 0, "failure_count": 0, "success_rate": None,
                "p95_latency_ms": None, "circuit_state": "CLOSED", "recorded_at": None,
            },
        )
    total = row.success_count + row.failure_count
    return JSONResponse(
        status_code=200,
        content={
            "gateway": name,
            "payment_method": row.payment_method,
            "success_count": row.success_count,
            "failure_count": row.failure_count,
            "success_rate": (row.success_count / total) if total > 0 else None,
            "p95_latency_ms": row.p95_latency_ms,
            "circuit_state": row.circuit_state,
            "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None,
        },
    )


@router.put("/{name}/config")
def update_gateway_config(
    name: str,
    body: GatewayConfigUpdate,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
) -> JSONResponse:
    config = db.get(GatewayConfig, name)
    if config is None:
        return error_response(404, "GATEWAY_NOT_FOUND", f"No gateway configured with name {name!r}.")

    updates = body.model_dump(exclude_unset=True)
    for field, value in updates.items():
        setattr(config, field, value)
    db.commit()
    db.refresh(config)
    return JSONResponse(status_code=200, content=_config_to_dict(config))
