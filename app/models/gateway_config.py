import datetime

from sqlalchemy import TIMESTAMP, BigInteger, Boolean, Integer, Numeric, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class GatewayConfig(Base):
    """Maps to the existing `gateway_config` table (PDF Section A3.3:
    "circuit breaker configuration ... must be stored in the database and
    be changeable without redeployment"). Not created here -- already
    exists via the initial schema migration.
    """

    __tablename__ = "gateway_config"

    gateway: Mapped[str] = mapped_column(String(50), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    supported_payment_methods: Mapped[list | None] = mapped_column(JSONB)
    cost_percent: Mapped[float | None] = mapped_column(Numeric(5, 4))
    cost_fixed_paise: Mapped[int | None] = mapped_column(BigInteger)
    circuit_breaker_failure_threshold: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="5"
    )
    circuit_breaker_timeout_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="30"
    )
    circuit_breaker_half_open_test_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
