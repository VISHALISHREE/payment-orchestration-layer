"""Mock UPI adapter.

Two things make UPI genuinely different from the other three gateways,
both directly from the PDF, not invented here:

1. **No separate capture phase.** PDF Section A1.3: "Auth + Capture: N/A
   (instant)". A successful authorize() already represents the completed
   debit. `capture()` is still implemented, to satisfy the uniform
   `PaymentGatewayAdapter` interface, but it does not simulate a second
   gateway call -- it simply re-confirms the already-settled amount. It
   does NOT consult `mock.response`, because there is no real second
   phase for a mock response to describe.

2. **Mandate expiry is a distinct, confirmed outcome from a generic
   timeout.** PDF failure scenario FS-12: the customer has a 5-minute
   window to approve a UPI collect request; if they don't, the correct
   behavior is "AUTH_INITIATED -> AUTH_EXPIRED... No retry is attempted
   (UPI collect cannot be force-retried)." This is NOT the same as "we
   don't know what happened" (PENDING_OR_PROCESSING) -- NPCI/the PSP
   explicitly confirms the window lapsed, so it is a CONFIRMED_FAILURE,
   just one whose RetrySafety is NOT_SAFE_OR_UNVERIFIED (the PDF's own
   "cannot be force-retried" rule), which is already the correct default
   behavior for any confirmed failure in this project -- so expressing it
   as CONFIRMED_FAILURE costs nothing extra and is more accurate than
   lumping it in with genuine network uncertainty.

Auth timeout / mandate window: 60 seconds per PDF Section A1.3 (the PDF's
general gateway-timeout table; FS-12's own 5-minute collect-approval
window is the separate, UPI-specific condition modeled via
`mock.response == "expired"` below, not this constant).
"""

from __future__ import annotations

from app.gateways.base import (
    BaseMockGatewayAdapter,
    GatewayResult,
    MockControl,
    OutcomeCategory,
    PaymentRequest,
    RetrySafety,
)


class UPIMockAdapter(BaseMockGatewayAdapter):
    name = "upi"
    AUTH_TIMEOUT_SECONDS = 60
    DECLINE_STATUS = "declined"

    def _expired_result(self, amount_paise: int | None, existing_reference: str | None) -> GatewayResult:
        return GatewayResult(
            category=OutcomeCategory.CONFIRMED_FAILURE,
            retry_safety=RetrySafety.NOT_SAFE_OR_UNVERIFIED,
            raw_provider_status="expired",
            gateway_reference=existing_reference,
            amount_paise=amount_paise,
            detail=(
                "UPI collect mandate window elapsed without customer "
                "approval (PDF failure scenario FS-12). Confirmed, "
                "terminal -- per the PDF, UPI collect cannot be "
                "force-retried, hence NOT_SAFE_OR_UNVERIFIED rather than "
                "SAFE_TO_RETRY."
            ),
        )

    def authorize(self, request: PaymentRequest) -> GatewayResult:
        if request.mock.response == "expired":
            return self._expired_result(request.amount_paise, None)
        return self._simulate(request.mock, request.amount_paise, success_status="success")

    def capture(
        self, gateway_reference: str | None, amount_paise: int, mock: MockControl = MockControl()
    ) -> GatewayResult:
        # No second phase to simulate -- see module docstring. mock is
        # accepted only to satisfy the shared interface and is
        # intentionally ignored.
        del mock
        return GatewayResult(
            category=OutcomeCategory.CONFIRMED_SUCCESS,
            retry_safety=None,
            raw_provider_status="success",
            gateway_reference=gateway_reference or self._generate_reference(),
            amount_paise=amount_paise,
            detail="UPI has no separate capture phase; the amount was already debited at authorize() time.",
        )

    def refund(
        self, gateway_reference: str | None, amount_paise: int, mock: MockControl = MockControl()
    ) -> GatewayResult:
        return self._simulate(
            mock, amount_paise, success_status="refunded", existing_reference=gateway_reference
        )

    def void(self, gateway_reference: str | None, mock: MockControl = MockControl()) -> GatewayResult:
        # UPI has no authorization hold to release -- authorize() already
        # performs an instant, final debit (see module docstring and PDF
        # Section A1.3: "Auth + Capture: N/A (instant)"). Voiding money
        # that has already moved is a refund, not a void. Rather than
        # inventing void support UPI doesn't have, this always reports a
        # clean, confirmed "not supported" -- deliberately ignoring `mock`
        # entirely, since there is no real capability here for a test
        # header to simulate succeeding.
        return GatewayResult(
            category=OutcomeCategory.CONFIRMED_FAILURE,
            retry_safety=RetrySafety.NOT_SAFE_OR_UNVERIFIED,
            raw_provider_status="void_not_supported_upi_is_single_phase",
            gateway_reference=gateway_reference,
            amount_paise=None,
            detail=(
                "UPI has no authorization-hold concept to void -- "
                "authorize() already performs a final debit. Use refund() "
                "instead to return funds for a UPI transaction."
            ),
        )

    def check_status(
        self,
        gateway_reference: str | None,
        merchant_reference: str,
        mock: MockControl = MockControl(),
    ) -> GatewayResult:
        del merchant_reference
        if mock.response == "expired":
            return self._expired_result(None, gateway_reference)
        return self._simulate(
            mock, None, success_status="success", existing_reference=gateway_reference
        )
