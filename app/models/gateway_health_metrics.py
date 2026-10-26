import datetime

from sqlalchemy import TIMESTAMP, BigInteger, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class GatewayHealthMetric(Base):
    """Maps to the existing `gateway_health_metrics` table.

    Used two ways in this project:
    1. Seeded, historical rows (one per gateway) derived from the PDF's
       Section A3.4 performance dataset -- gives the router real numbers
       to score against from a cold start.
    2. New rows appended by CircuitBreakerService as real (mock) traffic
       happens -- kept as an append-only time series (never UPDATEd), so
       "current state" for a (gateway, payment_method) is always "the most
       recently recorded row," consistent with this table's own name and
       the PDF's description of it as per-window aggregates, not a single
       mutable current-state row.
    """

    __tablename__ = "gateway_health_metrics"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    gateway: Mapped[str] = mapped_column(String(50), nullable=False)
    payment_method: Mapped[str | None] = mapped_column(String(50))
    window_start: Mapped[datetime.datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    success_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    p95_latency_ms: Mapped[int | None] = mapped_column(Integer)
    circuit_state: Mapped[str] = mapped_column(String(20), nullable=False, server_default="CLOSED")
    recorded_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
