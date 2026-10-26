"""Mock Razorpay adapter.

Status vocabulary grounded in docs/provider-behavior-research.md Section 2.1
(Razorpay's own documented Payments entity: created/authorized/captured/
refunded/failed -- no `pending` value exists for standard payments, which
is exactly why a timeout/5xx/rate-limit here resolves to
PENDING_OR_PROCESSING via the shared transport-level vocabulary in
BaseMockGatewayAdapter rather than any Razorpay-specific "pending" status
that doesn't actually exist).

Auth timeout window (30s) per PDF Section A1.3 -- documentation only, never
actually slept (see app.gateways.base.MockControl.delay_ms).
"""

from __future__ import annotations

from app.gateways.base import BaseMockGatewayAdapter, GatewayResult, MockControl, PaymentRequest


class RazorpayMockAdapter(BaseMockGatewayAdapter):
    name = "razorpay"
    AUTH_TIMEOUT_SECONDS = 30
    DECLINE_STATUS = "failed"  # [VERIFIED] docs/provider-behavior-research.md Section 2.1

    def authorize(self, request: PaymentRequest) -> GatewayResult:
        return self._simulate(request.mock, request.amount_paise, success_status="authorized")

    def capture(
        self, gateway_reference: str | None, amount_paise: int, mock: MockControl = MockControl()
    ) -> GatewayResult:
        return self._simulate(
            mock, amount_paise, success_status="captured", existing_reference=gateway_reference
        )

    def refund(
        self, gateway_reference: str | None, amount_paise: int, mock: MockControl = MockControl()
    ) -> GatewayResult:
        return self._simulate(
            mock, amount_paise, success_status="refunded", existing_reference=gateway_reference
        )

    def void(self, gateway_reference: str | None, mock: MockControl = MockControl()) -> GatewayResult:
        return self._simulate(mock, None, success_status="voided", existing_reference=gateway_reference)

    def check_status(
        self,
        gateway_reference: str | None,
        merchant_reference: str,
        mock: MockControl = MockControl(),
    ) -> GatewayResult:
        # merchant_reference is accepted to match the interface (a real
        # adapter would need it when gateway_reference is unknown) but the
        # mock doesn't maintain real state -- the caller's `mock` parameter
        # is the sole source of truth for what this check should reveal.
        del merchant_reference
        return self._simulate(
            mock, None, success_status="captured", existing_reference=gateway_reference
        )
