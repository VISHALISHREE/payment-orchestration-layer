import datetime
import uuid

from sqlalchemy import TIMESTAMP, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ReconciliationLog(Base):
    """Maps to the existing `reconciliation_log` table (PDF Section A5.5).
    One row per transaction examined in a reconciliation run (`run_id`
    groups all rows from the same run together).
    """

    __tablename__ = "reconciliation_log"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("transactions.id")
    )
    internal_state: Mapped[str | None] = mapped_column(String(30))
    gateway_state: Mapped[str | None] = mapped_column(String(30))
    discrepancy_type: Mapped[str | None] = mapped_column(String(50))
    resolution: Mapped[str | None] = mapped_column(String(50))
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
