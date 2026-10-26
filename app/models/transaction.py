import datetime
import uuid

from sqlalchemy import TIMESTAMP, BigInteger, ForeignKey, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Transaction(Base):
    """Maps to the existing `transactions` table (see
    docs/database-schema.md and migrations/versions/729c4f4a4d44_initial_schema.py
    for the authoritative schema this mirrors). This model does not create
    or alter the table — it already exists.
    """

    __tablename__ = "transactions"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id"), nullable=False
    )
    merchant_order_id: Mapped[str] = mapped_column(String(255), nullable=False)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    captured_amount_paise: Mapped[int | None] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="INR")
    state: Mapped[str] = mapped_column(String(30), nullable=False)
    gateway: Mapped[str | None] = mapped_column(String(50))
    gateway_reference: Mapped[str | None] = mapped_column(String(255))
    payment_method: Mapped[str | None] = mapped_column(String(50))
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    # onupdate=func.clock_timestamp() -- deliberately clock_timestamp(), not
    # now()/transaction_timestamp(). now() is frozen at the *start of the
    # current transaction* in Postgres, so two statements inside the same
    # transaction (e.g. the test fixtures' savepoint-wrapped transaction,
    # or any future multi-step transaction in real usage) would get an
    # identical created_at and updated_at even though real time passed
    # between them. clock_timestamp() reflects actual wall-clock time at
    # each statement, avoiding that. This column previously used Python's
    # own clock, set explicitly in state_machine.py -- comparing that
    # against created_at's Postgres-clock value was separately flaky from
    # clock skew between the two processes. Both issues found during
    # Phase 3 validation; fixed at the source rather than papering over
    # the symptom in the test.
    updated_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.clock_timestamp(),
    )
