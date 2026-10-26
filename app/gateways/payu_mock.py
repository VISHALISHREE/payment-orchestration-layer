"""Mock PayU adapter.

Status vocabulary grounded in docs/provider-behavior-research.md Section 3.1
(PayU's own "Payment State Explanations" page):
  - `auth`   [VERIFIED] -- bank has authorized AND DEBITED the amount, but
    PayU has not yet captured it. This is why a successful authorize()
    here already represents CONFIRMED_SUCCESS (money moved), exactly like
    every other gateway's authorize() in this project -- PayU just uses a
    different word for the same "funds moved, not yet captured" state.
  - `captured` [VERIFIED] -- transaction completed.
  - `failed`   [VERIFIED] -- one of several PayU failure buckets
    (userCancelled/bounced/dropped/failed/autoRefund exist too, but are
    not separately modeled here -- out of scope for this task, which only
    needs one representative confirmed-decline value).
  - refund success status (`refunded`) is NOT independently verified
    against PayU's refund API docs; used as a clear mock label only.

Auth timeout window (45s) per PDF Section A1.3.
"""

from __future__ import annotations

from app.gateways.base import BaseMockGatewayAdapter, GatewayResult, MockControl, PaymentRequest


class PayUMockAdapter(BaseMockGatewayAdapter):
    name = "payu"
    AUTH_TIMEOUT_SECONDS = 45
    DECLINE_STATUS = "failed"  # [VERIFIED] docs/provider-behavior-research.md Section 3.1

    def authorize(self, request: PaymentRequest) -> GatewayResult:
        return self._simulate(request.mock, request.amount_paise, success_status="auth")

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
        del merchant_reference
        return self._simulate(
            mock, None, success_status="captured", existing_reference=gateway_reference
        )
