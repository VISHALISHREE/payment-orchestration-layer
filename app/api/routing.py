"""Routing configuration endpoints -- PDF Section A7.1 items 17-18
(GET/PUT /api/v1/routing/config), backing the "weights are configurable
and stored in the database (not hardcoded)" requirement (A3.1) with an
actual API, not just a DB row only reachable via a manual migration/SQL.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from app.core.auth import get_current_merchant
from app.core.errors import error_response
from app.db.session import get_db
from app.models.merchant import Merchant
from app.models.routing_config import RoutingConfig

router = APIRouter(prefix="/api/v1/routing", tags=["routing"])

_CONFIG_KEY = "default"


class RoutingConfigUpdate(BaseModel):
    weight_success_rate: float = Field(ge=0, le=1)
    weight_latency: float = Field(ge=0, le=1)
    weight_cost: float = Field(ge=0, le=1)
    weight_health: float = Field(ge=0, le=1)
    weight_fit: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def _weights_sum_to_one(self) -> "RoutingConfigUpdate":
        total = (
            self.weight_success_rate + self.weight_latency + self.weight_cost
            + self.weight_health + self.weight_fit
        )
        # Matches routing_config's own DB-level CHECK constraint (see
        # app/models/routing_config.py) -- validated here too so a bad
        # request gets a clean 422 in this project's standard error
        # envelope instead of a raw IntegrityError/500.
        if abs(total - 1.0) > 0.001:
            raise ValueError(f"weights must sum to 1.0 (got {total})")
        return self


def _to_dict(c: RoutingConfig) -> dict:
    return {
        "config_key": c.config_key,
        "weight_success_rate": float(c.weight_success_rate),
        "weight_latency": float(c.weight_latency),
        "weight_cost": float(c.weight_cost),
        "weight_health": float(c.weight_health),
        "weight_fit": float(c.weight_fit),
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


@router.get("/config")
def get_routing_config(
    db: Session = Depends(get_db), current_merchant: Merchant = Depends(get_current_merchant)
) -> JSONResponse:
    config = db.get(RoutingConfig, _CONFIG_KEY)
    if config is None:
        return error_response(404, "ROUTING_CONFIG_NOT_FOUND", "No routing_config row found.")
    return JSONResponse(status_code=200, content=_to_dict(config))


@router.put("/config")
def update_routing_config(
    body: RoutingConfigUpdate,
    db: Session = Depends(get_db),
    current_merchant: Merchant = Depends(get_current_merchant),
) -> JSONResponse:
    config = db.get(RoutingConfig, _CONFIG_KEY)
    if config is None:
        return error_response(404, "ROUTING_CONFIG_NOT_FOUND", "No routing_config row found.")
    config.weight_success_rate = body.weight_success_rate
    config.weight_latency = body.weight_latency
    config.weight_cost = body.weight_cost
    config.weight_health = body.weight_health
    config.weight_fit = body.weight_fit
    db.commit()
    db.refresh(config)
    return JSONResponse(status_code=200, content=_to_dict(config))
