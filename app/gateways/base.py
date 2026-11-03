"""Payment gateway adapter interface and shared result types.

Traces to:
  - PDF Section A8.5 / docs/payment-outcome-design-proposal.md Section 4 --
    the conceptual `PaymentGatewayAdapter` interface (authorize/capture/
    refund/check_status) with an explicit, normalized outcome taxonomy.
  - PDF Section B4.3 -- the mock-gateway control headers
    (`X-Mock-Response`, `X-Mock-Delay-Ms`, `X-Mock-Gateway-Down`) that the
    automated test harness uses to drive every one of the 15 failure
    scenarios deterministically.
  - docs/payment-outcome-handling.md Sections 2-9 -- the six-category
    outcome policy this module's five-category `OutcomeCategory` enum
    consolidates (per the design proposal's own Section 1 mapping table).

Design decision, stated once here rather than repeated per adapter: every
adapter operation returns a `GatewayResult` carrying an explicit
`OutcomeCategory` -- it never raises an exception for an *expected*
gateway condition (decline, timeout, 5xx, rate-limit, gateway-down,
unrecognized). Exceptions are reserved for genuine programming errors.
This is what lets the (future) orchestration layer inspect `.category`
uniformly instead of catching a different exception type for every kind
of "the gateway didn't give us a clean yes," and is what requirement #6
("never classify an ambiguous condition as confirmed failure without
evidence") looks like enforced at the type level rather than as a prose
rule someone has to remember.

Mock control fields (`MockControl`) are the adapter-level equivalent of
the PDF's HTTP `X-Mock-*` headers, NOT a parser for them. Translating an
actual incoming HTTP request's headers into a `MockControl` instance is
the API layer's job (a future task) -- these adapters must stay testable
as plain Python with zero FastAPI/HTTP involvement, which is also why
nothing here imports `fastapi`.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol


class OutcomeCategory(str, Enum):
    """The five outcome categories from
    docs/payment-outcome-design-proposal.md Section 1. Every adapter
    operation resolves to exactly one of these -- never a bare `None`,
    a generic exception, or a silent fallthrough.
    """

    CONFIRMED_SUCCESS = "confirmed_success"
    CONFIRMED_FAILURE = "confirmed_failure"
    PENDING_OR_PROCESSING = "pending_or_processing"
    AMBIGUOUS_OR_UNKNOWN = "ambiguous_or_unknown"
    UNRECOGNIZED_PROVIDER_RESPONSE = "unrecognized_provider_response"


class RetrySafety(str, Enum):
    """Only meaningful when `GatewayResult.category == CONFIRMED_FAILURE`.
    Encodes the three-condition retry gate from
    docs/payment-outcome-design-proposal.md Section 2.0 directly in the
    type system, so "confirmed failure" can never be read by calling code
    as implicitly meaning "retry is authorized."

    `SAFE_TO_RETRY` must be actively opted into, per decline reason, per
    provider, with evidence -- never the reverse. None of the mock
    adapters in this project currently set it; every simulated decline
    defaults to `NOT_SAFE_OR_UNVERIFIED`, matching the design proposal's
    own documented, deliberate conclusion (Section 6/Summary) that no
    automated payment-creation retry is authorized for any provider yet.
    """

    SAFE_TO_RETRY = "safe_to_retry"
    NOT_SAFE_OR_UNVERIFIED = "not_safe_or_unverified"


# Condition 3 of docs/payment-outcome-design-proposal.md Section 2.0: a
# confirmed decline must also be consistent with this project's own
# idempotency protections AND the specific provider's documented retry
# behavior before an automatic failover attempt is permitted on it --
# being classified RetrySafety.SAFE_TO_RETRY (condition 2) is necessary
# but NOT sufficient on its own. This is a SEPARATE, independently
# enforced gate, keyed on the gateway that just produced the decline
# (never the candidate being failed over TO, which goes through ordinary
# routing regardless of this set).
#
# PayU is deliberately excluded: docs/provider-behavior-research.md
# Section 7 item 2 flags that PayU's behavior when a txnid from a failed
# attempt is reused has never been confirmed against PayU's own
# documentation. Until that gap is independently closed, a PayU decline
# cannot satisfy condition 3 -- regardless of how clean the decline looks,
# and regardless of what RetrySafety value is attached to it (including
# the mock-only test scenario below, which exists only to exercise the
# orchestration mechanism, not to assert anything about PayU specifically).
#
# Razorpay/Stripe/UPI's own real-world retry/idempotency behavior has NOT
# been independently verified either -- their presence here only means
# no SPECIFIC documented gap like PayU's has been identified blocking
# them. No real adapter decline currently sets SAFE_TO_RETRY (see
# DECLINE_STATUS handling below), so this set has no effect on any real
# gateway outcome today; it only governs whether the mock-only test
# scenario is allowed to drive a failover for a given gateway name.
FAILOVER_RETRY_POLICY_VERIFIED_GATEWAYS: frozenset[str] = frozenset({"razorpay", "stripe", "upi"})


@dataclass(frozen=True)
class MockControl:
    """The adapter-level equivalent of one call's `X-Mock-*` headers
    (PDF Section B4.3).

    `response` recognizes: "success", "decline", "timeout", "server-error",
    "rate-limit", "decline_retryable_mock_only". Anything else (including
    None with no gateway_down) is treated as "success" by default --
    EXCEPT a non-empty, unrecognized string, which deliberately falls
    through to `OutcomeCategory.UNRECOGNIZED_PROVIDER_RESPONSE` (see
    `BaseMockGatewayAdapter._simulate`) rather than silently defaulting to
    success or failure.

    `"decline_retryable_mock_only"` is a MOCK-ONLY test scenario, named
    explicitly to make its limited purpose impossible to miss: it exists
    solely to exercise the cross-gateway failover ORCHESTRATION mechanism
    (app/api/payments.py) end-to-end in tests, by producing a
    `CONFIRMED_FAILURE` with `RetrySafety.SAFE_TO_RETRY` on demand. It is
    NOT evidence about any real payment gateway's actual retry safety --
    every real adapter's ordinary "decline" response (below) continues to
    report `RetrySafety.NOT_SAFE_OR_UNVERIFIED` unconditionally, exactly as
    before this scenario was added. See
    `app.gateways.base.FAILOVER_RETRY_POLICY_VERIFIED_GATEWAYS` for the
    separate, independent gate (condition 3) that still applies on top of
    this.

    `delay_ms` is applied as a real `time.sleep()` before responding --
    this is the mechanism for testing an orchestrator's own client-side
    timeout/circuit-breaker logic against a controlled, short delay. It is
    independent of `response == "timeout"`, which instead simulates "no
    response ever arrives" without any real waiting (so a unit test
    doesn't have to sleep for a gateway's real documented timeout window,
    e.g. Razorpay's real 30 seconds, to exercise that path).

    `gateway_down` simulates the request never reaching the gateway at all
    (DNS failure / connection refused -- PDF Section A1.1's "Merchant to
    Gateway" failure row), distinct from `response == "timeout"` (request
    sent, gateway received it, no response came back). Both are classified
    identically as `PENDING_OR_PROCESSING` per
    docs/payment-outcome-handling.md Sections 2.3/2.4 -- the distinction is
    preserved only in `raw_provider_status`/`detail` for diagnostics, not
    in the category, since neither condition is evidence that no charge
    occurred.
    """

    response: str | None = None
    delay_ms: int = 0
    gateway_down: bool = False


@dataclass(frozen=True)
class PaymentRequest:
    """Input to `PaymentGatewayAdapter.authorize()`.

    `merchant_reference` is this project's own transaction identifier
    (never the gateway's) -- matches the naming already used in
    `check_status()`'s signature in
    docs/payment-outcome-design-proposal.md Section 4.
    """

    merchant_reference: str
    amount_paise: int
    currency: str
    payment_method: str | None = None
    mock: MockControl = field(default_factory=MockControl)


@dataclass(frozen=True)
class GatewayResult:
    """The uniform return type of every `PaymentGatewayAdapter` operation.

    `gateway_reference` is populated only for outcomes where the gateway
    is confirmed to have created a record of the attempt (`CONFIRMED_SUCCESS`
    / `CONFIRMED_FAILURE`, i.e. a clean decline) -- it is deliberately left
    `None` for every "we don't actually know what happened" outcome
    (timeout, server-error, rate-limit, gateway-down), because asserting a
    reference exists for a request we never got confirmation was even
    processed would misrepresent exactly the uncertainty this whole design
    exists to preserve.
    """

    category: OutcomeCategory
    retry_safety: RetrySafety | None
    raw_provider_status: str
    gateway_reference: str | None
    amount_paise: int | None
    http_status: int | None = None
    detail: str | None = None


class PaymentGatewayAdapter(Protocol):
    """One adapter per gateway (Razorpay/Stripe/PayU/UPI).

    What stays inside each adapter: request/response shape, the specific
    provider's status vocabulary, gateway-specific quirks (e.g. UPI having
    no separate capture phase). What stays OUTSIDE every adapter, in the
    future orchestration layer instead: routing/gateway selection, retry
    and failover decisions, and the Section 2.0 retry-gate check itself.
    An adapter reports a normalized fact about one call; it never decides
    what happens next. Not implemented in this task, per its scope.
    """

    name: str

    def authorize(self, request: PaymentRequest) -> GatewayResult: ...

    def capture(
        self, gateway_reference: str | None, amount_paise: int, mock: MockControl = MockControl()
    ) -> GatewayResult: ...

    def refund(
        self, gateway_reference: str | None, amount_paise: int, mock: MockControl = MockControl()
    ) -> GatewayResult: ...

    def void(
        self, gateway_reference: str | None, mock: MockControl = MockControl()
    ) -> GatewayResult: ...

    def check_status(
        self,
        gateway_reference: str | None,
        merchant_reference: str,
        mock: MockControl = MockControl(),
    ) -> GatewayResult: ...


class BaseMockGatewayAdapter:
    """Shared simulation logic for all four mock adapters.

    Subclasses provide only what genuinely varies per provider: `name`,
    `AUTH_TIMEOUT_SECONDS` (documentation only -- never actually slept;
    see `MockControl.delay_ms`), and the real status vocabulary for a
    clean decline (`DECLINE_STATUS`), grounded in
    docs/provider-behavior-research.md where that research exists. The
    generic transport-level conditions (timeout/server-error/rate-limit/
    gateway-down) use shared, provider-neutral status strings, since those
    describe the *absence* of a provider response, not the provider's own
    vocabulary.
    """

    name: str = "mock"
    AUTH_TIMEOUT_SECONDS: int = 30
    DECLINE_STATUS: str = "failed"

    PENDING_TIMEOUT_STATUS = "no_response_timeout"
    PENDING_SERVER_ERROR_STATUS = "server_error"
    PENDING_RATE_LIMIT_STATUS = "rate_limited"
    PENDING_GATEWAY_DOWN_STATUS = "gateway_unreachable"

    def _generate_reference(self) -> str:
        return f"mock_{self.name}_{uuid.uuid4().hex[:16]}"

    def _simulate(
        self,
        mock: MockControl,
        amount_paise: int | None,
        *,
        success_status: str,
        existing_reference: str | None = None,
    ) -> GatewayResult:
        if mock.delay_ms:
            time.sleep(mock.delay_ms / 1000)

        if mock.gateway_down:
            return GatewayResult(
                category=OutcomeCategory.PENDING_OR_PROCESSING,
                retry_safety=None,
                raw_provider_status=self.PENDING_GATEWAY_DOWN_STATUS,
                gateway_reference=existing_reference,
                amount_paise=amount_paise,
                detail=(
                    "Simulated via X-Mock-Gateway-Down: the request never "
                    "reached the gateway. Outcome is unknown, not a "
                    "confirmed failure -- see docs/payment-outcome-handling.md "
                    "Section 2.4."
                ),
            )

        response = mock.response if mock.response else "success"

        if response == "success":
            return GatewayResult(
                category=OutcomeCategory.CONFIRMED_SUCCESS,
                retry_safety=None,
                raw_provider_status=success_status,
                gateway_reference=existing_reference or self._generate_reference(),
                amount_paise=amount_paise,
            )

        if response == "decline":
            return GatewayResult(
                category=OutcomeCategory.CONFIRMED_FAILURE,
                retry_safety=RetrySafety.NOT_SAFE_OR_UNVERIFIED,
                raw_provider_status=self.DECLINE_STATUS,
                gateway_reference=existing_reference or self._generate_reference(),
                amount_paise=amount_paise,
                detail=(
                    "Clean, confirmed decline. RetrySafety defaults to "
                    "NOT_SAFE_OR_UNVERIFIED because this specific decline "
                    "reason has not been individually verified as safe to "
                    "retry -- see docs/payment-outcome-design-proposal.md "
                    "Section 2.0, condition 2."
                ),
            )

        if response == "decline_retryable_mock_only":
            # MOCK-ONLY -- see MockControl's docstring above. Deliberately
            # the ONLY place in this entire codebase that ever sets
            # RetrySafety.SAFE_TO_RETRY; every real decline path below and
            # in every adapter subclass remains NOT_SAFE_OR_UNVERIFIED.
            return GatewayResult(
                category=OutcomeCategory.CONFIRMED_FAILURE,
                retry_safety=RetrySafety.SAFE_TO_RETRY,
                raw_provider_status="mock_retryable_decline_test_only",
                gateway_reference=existing_reference or self._generate_reference(),
                amount_paise=amount_paise,
                detail=(
                    "MOCK-ONLY scenario for testing the cross-gateway "
                    "failover orchestration mechanism -- NOT proof of any "
                    "real provider's decline-retry safety. See "
                    "docs/payment-outcome-design-proposal.md Section 2.0 "
                    "and app.gateways.base.FAILOVER_RETRY_POLICY_VERIFIED_GATEWAYS."
                ),
            )

        if response == "timeout":
            return GatewayResult(
                category=OutcomeCategory.PENDING_OR_PROCESSING,
                retry_safety=None,
                raw_provider_status=self.PENDING_TIMEOUT_STATUS,
                gateway_reference=existing_reference,
                amount_paise=amount_paise,
                detail=(
                    f"Simulated no-response timeout (real {self.name} auth "
                    f"timeout window: {self.AUTH_TIMEOUT_SECONDS}s, per PDF "
                    "Section A1.3). Outcome unknown -- must be resolved via "
                    "check_status(), never assumed failed."
                ),
            )

        if response == "server-error":
            return GatewayResult(
                category=OutcomeCategory.PENDING_OR_PROCESSING,
                retry_safety=None,
                raw_provider_status=self.PENDING_SERVER_ERROR_STATUS,
                gateway_reference=existing_reference,
                amount_paise=amount_paise,
                http_status=502,
                detail=(
                    "Simulated HTTP 502. Indeterminate, per Stripe's own "
                    "documented guidance cited in "
                    "docs/payment-outcome-handling.md Section 2.5 -- never "
                    "treated as a confirmed failure."
                ),
            )

        if response == "rate-limit":
            return GatewayResult(
                category=OutcomeCategory.PENDING_OR_PROCESSING,
                retry_safety=None,
                raw_provider_status=self.PENDING_RATE_LIMIT_STATUS,
                gateway_reference=existing_reference,
                amount_paise=amount_paise,
                http_status=429,
                detail=(
                    "Simulated HTTP 429. Treated conservatively as unknown "
                    "rather than a confirmed non-attempt -- not independently "
                    "verified that a rate-limited request can never have been "
                    "partially processed. PDF Section A8.4 governs backoff "
                    "behavior; that policy belongs to the orchestration "
                    "layer, not this adapter."
                ),
            )

        # Anything else: an explicit, visible fallback -- never silently
        # folded into CONFIRMED_SUCCESS, CONFIRMED_FAILURE, or
        # PENDING_OR_PROCESSING. Per
        # docs/payment-outcome-design-proposal.md Section 1.5.
        return GatewayResult(
            category=OutcomeCategory.UNRECOGNIZED_PROVIDER_RESPONSE,
            retry_safety=None,
            raw_provider_status=response,
            gateway_reference=existing_reference,
            amount_paise=amount_paise,
            detail=f"Mock response value '{response}' is not a recognised simulated outcome.",
        )
