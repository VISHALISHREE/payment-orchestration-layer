import datetime
import uuid

from sqlalchemy import TIMESTAMP, BigInteger, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Refund(Base):
    """Maps to the existing `refunds` table. One row per refund attempt
    against a transaction (a transaction may have multiple partial
    refunds over time) -- distinct from, but kept in step with, the
    parent Transaction's own REFUND_INITIATED/REFUNDED/PARTIALLY_REFUNDED/
    REFUND_FAILED states (app/services/state_machine.py), which track the
    transaction's overall refund status, not each individual attempt.
    """

    __tablename__ = "refunds"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("transactions.id"), nullable=False
    )
    gateway_refund_id: Mapped[str | None] = mapped_column(String(255))
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    state: Mapped[str] = mapped_column(String(30), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
