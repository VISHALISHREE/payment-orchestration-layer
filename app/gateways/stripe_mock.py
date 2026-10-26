"""Mock Stripe adapter.

Status vocabulary uses Stripe's well-known, publicly documented
PaymentIntent values (`requires_capture` after a manual-capture
authorization, `succeeded` after capture, `card_declined` as the standard
decline-code family). These specific strings were not re-verified against
Stripe's docs as part of this project's own research
(docs/provider-behavior-research.md only covers Razorpay/PayU/UPI) -- they
are used here as realistic, standard labels for mock output, not as a
claim backed by this project's own citation trail. Nothing about their
exact spelling affects this project's own classification logic, which
keys off `MockControl.response`, not the raw status string.

Auth timeout window (30s) per PDF Section A1.3.
"""

from __future__ import annotations

from app.gateways.base import BaseMockGatewayAdapter, GatewayResult, MockControl, PaymentRequest


class StripeMockAdapter(BaseMockGatewayAdapter):
    name = "stripe"
    AUTH_TIMEOUT_SECONDS = 30
    DECLINE_STATUS = "card_declined"

    def authorize(self, request: PaymentRequest) -> GatewayResult:
        return self._simulate(request.mock, request.amount_paise, success_status="requires_capture")

    def capture(
        self, gateway_reference: str | None, amount_paise: int, mock: MockControl = MockControl()
    ) -> GatewayResult:
        return self._simulate(
            mock, amount_paise, success_status="succeeded", existing_reference=gateway_reference
        )

    def refund(
        self, gateway_reference: str | None, amount_paise: int, mock: MockControl = MockControl()
    ) -> GatewayResult:
        return self._simulate(
            mock, amount_paise, success_status="refunded", existing_reference=gateway_reference
        )

    def void(self, gateway_reference: str | None, mock: MockControl = MockControl()) -> GatewayResult:
        # Stripe: canceling a PaymentIntent before capture -- the real
        # terminology is "canceled," used here as the mock's raw status.
        return self._simulate(mock, None, success_status="canceled", existing_reference=gateway_reference)

    def check_status(
        self,
        gateway_reference: str | None,
        merchant_reference: str,
        mock: MockControl = MockControl(),
    ) -> GatewayResult:
        del merchant_reference
        return self._simulate(
            mock, None, success_status="succeeded", existing_reference=gateway_reference
        )
