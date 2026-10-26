import datetime
import uuid

from sqlalchemy import TIMESTAMP, Boolean, ForeignKey, Numeric, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class GatewayRoute(Base):
    """Maps to the existing `gateway_routes` table -- one row per gateway
    considered for a transaction, recording its full score breakdown
    (PDF Section A3.2), with `selected` marking the winner. The table's
    own partial unique index enforces at most one selected row per
    transaction at the database level.
    """

    __tablename__ = "gateway_routes"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("transactions.id"), nullable=False
    )
    gateway: Mapped[str] = mapped_column(String(50), nullable=False)
    score: Mapped[float | None] = mapped_column(Numeric(5, 4))
    success_rate_component: Mapped[float | None] = mapped_column(Numeric(5, 4))
    latency_component: Mapped[float | None] = mapped_column(Numeric(5, 4))
    cost_component: Mapped[float | None] = mapped_column(Numeric(5, 4))
    health_component: Mapped[float | None] = mapped_column(Numeric(5, 4))
    fit_component: Mapped[float | None] = mapped_column(Numeric(5, 4))
    selected: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
