import datetime
import uuid

from sqlalchemy import TIMESTAMP, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class TransactionStateLog(Base):
    """Maps to the existing, append-only `transaction_state_log` table.

    The database column is literally named `metadata`, which SQLAlchemy's
    declarative Base reserves as a class attribute — so the Python attribute
    here is named `event_metadata` while still mapping to the real DB column
    `metadata` (first positional arg to mapped_column below).

    This table has a database trigger (see
    migrations/versions/6b8f3a667d11_audit_log_protection_trigger.py) that
    rejects any UPDATE/DELETE — rows must only ever be inserted, never
    modified, by this model or any other code.
    """

    __tablename__ = "transaction_state_log"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("transactions.id"), nullable=False
    )
    from_state: Mapped[str | None] = mapped_column(String(30))
    to_state: Mapped[str] = mapped_column(String(30), nullable=False)
    event: Mapped[str] = mapped_column(String(100), nullable=False)
    gateway_reference: Mapped[str | None] = mapped_column(String(255))
    gateway_response: Mapped[dict | None] = mapped_column(JSONB)
    event_metadata: Mapped[dict | None] = mapped_column("metadata", JSONB)
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    created_by: Mapped[str | None] = mapped_column(String(100))
