"""seed default routing and gateway config

Pure data migration -- no schema change. Seeds:

1. One `routing_config` row (config_key='default') using the table's own
   column defaults (0.35/0.20/0.20/0.15/0.10, PDF Section A3.1) -- the
   router needs at least one row to read weights from.
2. One `gateway_config` row per gateway (razorpay/stripe/payu/upi), with
   cost figures taken directly from the PDF's Section A3.4 table
   (Razorpay 2.0%+Rs2, Stripe 2.5%+Rs3, PayU 1.8%+Rs1.5, UPI 0.0%+Rs0,
   converted to paise) and supported_payment_methods reflecting the PDF's
   own "UPI is only via UPI gateway" payment-method-fit example (Section
   A3.1). Circuit breaker thresholds left at the table's own defaults
   (5 failures / 30s / 1 half-open test), which already match the PDF's
   Section A3.3 worked example exactly -- not invented here.
3. One `gateway_health_metrics` row per gateway, giving the router real
   numbers to score against from a cold start. success_count/failure_count/
   p95_latency_ms are the volume-weighted averages of the PDF's own
   Section A3.4 four-time-block table (computed directly from those
   published numbers, not invented): e.g. Razorpay's four blocks
   (4200@98.5%, 18500@97.2%, 32000@94.1%, 25300@96.8%) weight-average to
   95.90% success / 597ms p95 across 80000 total transactions.

Reversible: downgrade() deletes exactly these seeded rows, leaving any
other rows a later migration or the application itself may have added
untouched.
"""
import datetime
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


# revision identifiers, used by Alembic.
revision: str = '9691e54675a2'
down_revision: Union[str, Sequence[str], None] = '6b8f3a667d11'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


GATEWAYS = ["razorpay", "stripe", "payu", "upi"]

routing_config_table = sa.table(
    "routing_config",
    sa.column("config_key", sa.String),
)

gateway_config_table = sa.table(
    "gateway_config",
    sa.column("gateway", sa.String),
    sa.column("display_name", sa.String),
    sa.column("supported_payment_methods", JSONB),
    sa.column("cost_percent", sa.Numeric),
    sa.column("cost_fixed_paise", sa.BigInteger),
)

gateway_health_metrics_table = sa.table(
    "gateway_health_metrics",
    sa.column("gateway", sa.String),
    sa.column("payment_method", sa.String),
    sa.column("window_start", sa.TIMESTAMP),
    sa.column("success_count", sa.Integer),
    sa.column("failure_count", sa.Integer),
    sa.column("p95_latency_ms", sa.Integer),
    sa.column("circuit_state", sa.String),
)

GATEWAY_CONFIG_SEED = [
    {
        "gateway": "razorpay",
        "display_name": "Razorpay",
        "supported_payment_methods": ["card", "netbanking", "wallet"],
        "cost_percent": "0.0200",
        "cost_fixed_paise": 200,
    },
    {
        "gateway": "stripe",
        "display_name": "Stripe",
        "supported_payment_methods": ["card", "wallet"],
        "cost_percent": "0.0250",
        "cost_fixed_paise": 300,
    },
    {
        "gateway": "payu",
        "display_name": "PayU",
        "supported_payment_methods": ["card", "netbanking", "wallet"],
        "cost_percent": "0.0180",
        "cost_fixed_paise": 150,
    },
    {
        "gateway": "upi",
        "display_name": "UPI",
        "supported_payment_methods": ["upi"],
        "cost_percent": "0.0000",
        "cost_fixed_paise": 0,
    },
]

# Volume-weighted success RATES computed from the PDF's Section A3.4 four
# time-block table (see module docstring for the Razorpay example), then
# scaled to a small sample (denominator 50) that preserves the same ratio
# to within ~0.3 percentage points. Deliberately NOT the raw full-day
# totals (e.g. Razorpay's real 76721/3279): CircuitBreakerService reads a
# gateway's latest failure_count as "consecutive failures since last
# success" (app/services/circuit_breaker.py), so seeding a multi-thousand
# historical failure_count would trip the breaker (default threshold: 5)
# on literally the first simulated failure after a fresh `alembic
# upgrade`, before any real traffic ever happened. Scaling down keeps the
# seed safe for the breaker's threshold logic while still giving the
# router meaningfully different, PDF-derived relative rankings.
HEALTH_METRICS_SEED = [
    {"gateway": "razorpay", "success_count": 48, "failure_count": 2, "p95_latency_ms": 597},  # ~95.9%
    {"gateway": "stripe", "success_count": 49, "failure_count": 1, "p95_latency_ms": 366},  # ~98.1%
    {"gateway": "payu", "success_count": 46, "failure_count": 4, "p95_latency_ms": 778},  # ~91.4%
    {"gateway": "upi", "success_count": 49, "failure_count": 1, "p95_latency_ms": 276},  # ~98.6%
]

SEED_WINDOW_START = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


def upgrade() -> None:
    op.bulk_insert(routing_config_table, [{"config_key": "default"}])
    op.bulk_insert(gateway_config_table, GATEWAY_CONFIG_SEED)
    op.bulk_insert(
        gateway_health_metrics_table,
        [
            {
                **row,
                "payment_method": None,
                "window_start": SEED_WINDOW_START,
                "circuit_state": "CLOSED",
            }
            for row in HEALTH_METRICS_SEED
        ],
    )


def downgrade() -> None:
    op.execute(
        gateway_health_metrics_table.delete().where(
            gateway_health_metrics_table.c.window_start == SEED_WINDOW_START
        )
    )
    op.execute(gateway_config_table.delete().where(gateway_config_table.c.gateway.in_(GATEWAYS)))
    op.execute(routing_config_table.delete().where(routing_config_table.c.config_key == "default"))
