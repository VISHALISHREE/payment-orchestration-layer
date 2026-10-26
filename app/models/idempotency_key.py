import datetime
import uuid

from sqlalchemy import TIMESTAMP, ForeignKey, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class IdempotencyKey(Base):
    """Maps to the existing `idempotency_keys` table. Columns verified
    directly against the live database (information_schema / pg_constraint)
    before writing this model — see Phase 3 chat for the verification
    output. No schema changes were made.

    Composite primary key (merchant_id, key) — this is the Error #1 fix
    from the schema-review phase (see docs/errors-found.md): idempotency
    keys are scoped per merchant, not globally unique.
    """

    __tablename__ = "idempotency_keys"

    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id"), primary_key=True
    )
    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="PROCESSING")
    response_code: Mapped[int | None] = mapped_column(Integer)
    response_body: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    # server_default mirrors the real DB default declared in the migration
    # (now() + interval '24 hours'). Using text() here, matching the exact
    # SQL expression, rather than trying to compute it in Python -- without
    # this, SQLAlchemy doesn't know a server-side default exists and sends
    # an explicit NULL on INSERT instead of omitting the column.
    expires_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=text("(now() + interval '24 hours')"),
    )
