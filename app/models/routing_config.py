import datetime

from sqlalchemy import TIMESTAMP, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class RoutingConfig(Base):
    """Maps to the existing `routing_config` table (PDF Section A3.1: "The
    weights are configurable and stored in the database (not hardcoded)").
    The table's own CHECK constraint enforces all five weights sum to
    exactly 1.000 using NUMERIC arithmetic (no floating-point rounding
    risk) -- this is the direct schema-level fix for Error #5 in
    docs/errors-found.md (the PDF's own worked routing-score example used
    component values impossible under its own formula).
    """

    __tablename__ = "routing_config"

    config_key: Mapped[str] = mapped_column(String(50), primary_key=True)
    weight_success_rate: Mapped[float] = mapped_column(Numeric(4, 3), nullable=False, server_default="0.35")
    weight_latency: Mapped[float] = mapped_column(Numeric(4, 3), nullable=False, server_default="0.20")
    weight_cost: Mapped[float] = mapped_column(Numeric(4, 3), nullable=False, server_default="0.20")
    weight_health: Mapped[float] = mapped_column(Numeric(4, 3), nullable=False, server_default="0.15")
    weight_fit: Mapped[float] = mapped_column(Numeric(4, 3), nullable=False, server_default="0.10")
    updated_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
