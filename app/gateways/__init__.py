from app.gateways.base import (
    FAILOVER_RETRY_POLICY_VERIFIED_GATEWAYS,
    GatewayResult,
    MockControl,
    OutcomeCategory,
    PaymentGatewayAdapter,
    PaymentRequest,
    RetrySafety,
)
from app.gateways.payu_mock import PayUMockAdapter
from app.gateways.razorpay_mock import RazorpayMockAdapter
from app.gateways.stripe_mock import StripeMockAdapter
from app.gateways.upi_mock import UPIMockAdapter

# A plain name -> class lookup table, for convenience (e.g. constructing an
# adapter by the gateway name stored on a Transaction row). This is NOT
# gateway selection/routing logic -- it makes no decision about which
# gateway to use for a given payment. That decision belongs to the future
# orchestration/routing layer, out of scope for this task.
MOCK_ADAPTERS: dict[str, type[PaymentGatewayAdapter]] = {
    "razorpay": RazorpayMockAdapter,
    "stripe": StripeMockAdapter,
    "payu": PayUMockAdapter,
    "upi": UPIMockAdapter,
}

__all__ = [
    "FAILOVER_RETRY_POLICY_VERIFIED_GATEWAYS",
    "GatewayResult",
    "MockControl",
    "OutcomeCategory",
    "PaymentGatewayAdapter",
    "PaymentRequest",
    "RetrySafety",
    "PayUMockAdapter",
    "RazorpayMockAdapter",
    "StripeMockAdapter",
    "UPIMockAdapter",
    "MOCK_ADAPTERS",
]
