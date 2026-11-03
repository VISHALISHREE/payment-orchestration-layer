"""Tests for app/gateways/*.

These are pure Python unit tests -- no database, no FastAPI, no network.
Adapters are deliberately designed to be testable this way (see
app/gateways/base.py module docstring): they accept a `MockControl` value
object directly rather than parsing HTTP headers, so these tests exercise
exactly the same simulation logic the future API layer will drive, without
needing a running server or a TestClient.
"""

import time
import uuid

import pytest

from app.gateways import MOCK_ADAPTERS, PayUMockAdapter, RazorpayMockAdapter, StripeMockAdapter, UPIMockAdapter
from app.gateways.base import MockControl, OutcomeCategory, PaymentRequest, RetrySafety

ALL_ADAPTERS = [RazorpayMockAdapter(), StripeMockAdapter(), PayUMockAdapter(), UPIMockAdapter()]


def make_request(mock: MockControl, amount_paise: int = 10000) -> PaymentRequest:
    return PaymentRequest(
        merchant_reference="order-" + uuid.uuid4().hex,
        amount_paise=amount_paise,
        currency="INR",
        mock=mock,
    )


# ---------------------------------------------------------------------------
# 1. Registry / interface shape
# ---------------------------------------------------------------------------


def test_registry_maps_names_to_matching_adapter_classes():
    for name, adapter_cls in MOCK_ADAPTERS.items():
        instance = adapter_cls()
        assert instance.name == name


@pytest.mark.parametrize("adapter", ALL_ADAPTERS, ids=lambda a: a.name)
def test_adapter_exposes_the_full_interface(adapter):
    for method in ("authorize", "capture", "refund", "check_status"):
        assert callable(getattr(adapter, method, None)), f"{adapter.name} missing {method}()"


# ---------------------------------------------------------------------------
# 2. X-Mock-Response: success (default behavior requirement)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("adapter", ALL_ADAPTERS, ids=lambda a: a.name)
def test_no_mock_control_defaults_to_success(adapter):
    # A request with no mock field set at all (MockControl() default)
    # must behave as a normal successful payment -- the PDF's harness only
    # overrides behavior when it explicitly wants to.
    request = make_request(MockControl())
    result = adapter.authorize(request)
    assert result.category == OutcomeCategory.CONFIRMED_SUCCESS
    assert result.gateway_reference is not None
    assert result.amount_paise == request.amount_paise


@pytest.mark.parametrize("adapter", ALL_ADAPTERS, ids=lambda a: a.name)
def test_explicit_success_full_lifecycle(adapter):
    request = make_request(MockControl(response="success"), amount_paise=55000)
    auth_result = adapter.authorize(request)
    assert auth_result.category == OutcomeCategory.CONFIRMED_SUCCESS
    ref = auth_result.gateway_reference
    assert ref is not None

    capture_result = adapter.capture(ref, 55000, MockControl(response="success"))
    assert capture_result.category == OutcomeCategory.CONFIRMED_SUCCESS
    assert capture_result.gateway_reference == ref  # same transaction, not a new one

    refund_result = adapter.refund(ref, 55000, MockControl(response="success"))
    assert refund_result.category == OutcomeCategory.CONFIRMED_SUCCESS
    assert refund_result.gateway_reference == ref


# ---------------------------------------------------------------------------
# 3. X-Mock-Response: decline
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("adapter", ALL_ADAPTERS, ids=lambda a: a.name)
def test_decline_is_confirmed_failure_not_safe_to_retry_by_default(adapter):
    request = make_request(MockControl(response="decline"))
    result = adapter.authorize(request)
    assert result.category == OutcomeCategory.CONFIRMED_FAILURE
    assert result.retry_safety == RetrySafety.NOT_SAFE_OR_UNVERIFIED
    assert result.gateway_reference is not None  # the gateway did create a record of the attempt


@pytest.mark.parametrize("adapter", ALL_ADAPTERS, ids=lambda a: a.name)
def test_mock_only_retryable_decline_scenario_sets_safe_to_retry(adapter):
    """`decline_retryable_mock_only` is the ONE named, explicitly mock-only
    scenario that opts into RetrySafety.SAFE_TO_RETRY -- it exists solely
    to drive app/api/payments.py's cross-gateway failover orchestration in
    tests, and is NOT evidence about any real provider (see
    MockControl's and this response value's own docstrings in
    app/gateways/base.py). Every adapter shares this behavior via the
    common BaseMockGatewayAdapter._simulate() implementation.
    """
    request = make_request(MockControl(response="decline_retryable_mock_only"))
    result = adapter.authorize(request)
    assert result.category == OutcomeCategory.CONFIRMED_FAILURE
    assert result.retry_safety == RetrySafety.SAFE_TO_RETRY
    assert result.gateway_reference is not None
    assert "mock" in result.detail.lower()  # the result is honest about its own limited evidentiary status


def test_ordinary_decline_is_unaffected_by_the_new_mock_only_scenario_existing():
    """Regression guard, stated as its own test rather than relying only
    on test_decline_is_confirmed_failure_not_safe_to_retry_by_default
    above: adding the mock-only scenario must not have changed the
    ordinary "decline" branch's RetrySafety for any adapter -- requirement
    2's "existing ordinary decline simulations MUST remain
    NOT_SAFE_OR_UNVERIFIED."
    """
    for adapter in ALL_ADAPTERS:
        result = adapter.authorize(make_request(MockControl(response="decline")))
        assert result.retry_safety == RetrySafety.NOT_SAFE_OR_UNVERIFIED, adapter.name


# ---------------------------------------------------------------------------
# 4. X-Mock-Response: timeout / server-error / rate-limit -- requirement #6:
#    never a confirmed failure without evidence.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("adapter", ALL_ADAPTERS, ids=lambda a: a.name)
@pytest.mark.parametrize(
    "response, expected_http_status",
    [("timeout", None), ("server-error", 502), ("rate-limit", 429)],
)
def test_ambiguous_conditions_are_never_confirmed_failure(adapter, response, expected_http_status):
    request = make_request(MockControl(response=response))
    result = adapter.authorize(request)
    assert result.category == OutcomeCategory.PENDING_OR_PROCESSING
    assert result.category != OutcomeCategory.CONFIRMED_FAILURE
    assert result.retry_safety is None  # retry_safety is only meaningful for CONFIRMED_FAILURE
    assert result.gateway_reference is None  # no confirmation a record was ever created
    assert result.http_status == expected_http_status


# ---------------------------------------------------------------------------
# 5. X-Mock-Gateway-Down
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("adapter", ALL_ADAPTERS, ids=lambda a: a.name)
def test_gateway_down_is_pending_not_confirmed_failure(adapter):
    # gateway_down=True must win regardless of whatever `response` is also
    # set to -- the request never reached the gateway, so no response
    # value is even meaningful.
    request = make_request(MockControl(response="success", gateway_down=True))
    result = adapter.authorize(request)
    assert result.category == OutcomeCategory.PENDING_OR_PROCESSING
    assert result.gateway_reference is None
    assert result.raw_provider_status == "gateway_unreachable"


# ---------------------------------------------------------------------------
# 6. X-Mock-Delay-Ms -- actually sleeps, independent of `response`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("adapter", ALL_ADAPTERS, ids=lambda a: a.name)
def test_delay_ms_actually_delays(adapter):
    request = make_request(MockControl(response="success", delay_ms=30))
    start = time.perf_counter()
    result = adapter.authorize(request)
    elapsed_ms = (time.perf_counter() - start) * 1000
    assert elapsed_ms >= 30
    assert result.category == OutcomeCategory.CONFIRMED_SUCCESS  # delay doesn't change the outcome


# ---------------------------------------------------------------------------
# 7. Unrecognized response value -- requirement #5's fifth category
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("adapter", ALL_ADAPTERS, ids=lambda a: a.name)
def test_unrecognized_mock_response_is_its_own_category(adapter):
    request = make_request(MockControl(response="totally-made-up-value"))
    result = adapter.authorize(request)
    assert result.category == OutcomeCategory.UNRECOGNIZED_PROVIDER_RESPONSE
    assert result.category not in (
        OutcomeCategory.CONFIRMED_SUCCESS,
        OutcomeCategory.CONFIRMED_FAILURE,
    )
    assert result.raw_provider_status == "totally-made-up-value"


# ---------------------------------------------------------------------------
# 8. check_status() is independent of authorize() -- requirement #7
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("adapter", ALL_ADAPTERS, ids=lambda a: a.name)
def test_check_status_never_requires_a_new_payment_request(adapter):
    # check_status() takes only identifiers + a MockControl -- there is no
    # code path by which calling it could construct or send a new
    # PaymentRequest. Calling it repeatedly is a pure read, by construction.
    ref = "mock-ref-for-status-check"
    for _ in range(3):
        result = adapter.check_status(ref, "merchant-order-1", MockControl(response="success"))
        assert result.category == OutcomeCategory.CONFIRMED_SUCCESS
        assert result.gateway_reference == ref  # echoes the existing reference, never a fresh one


@pytest.mark.parametrize(
    "adapter", [RazorpayMockAdapter(), StripeMockAdapter(), PayUMockAdapter()], ids=lambda a: a.name
)
def test_late_success_pattern_fs04(adapter):
    """FS-04: capture returns a transient error, but a later status check
    reveals the capture actually succeeded. The orchestration layer isn't
    built yet, but the adapter must support exactly this two-step sequence.
    """
    request = make_request(MockControl(response="success"))
    auth = adapter.authorize(request)
    ref = auth.gateway_reference

    capture_attempt = adapter.capture(ref, request.amount_paise, MockControl(response="server-error"))
    assert capture_attempt.category == OutcomeCategory.PENDING_OR_PROCESSING

    status = adapter.check_status(ref, request.merchant_reference, MockControl(response="success"))
    assert status.category == OutcomeCategory.CONFIRMED_SUCCESS
    assert status.gateway_reference == ref


# ---------------------------------------------------------------------------
# 9. UPI-specific behavior
# ---------------------------------------------------------------------------


def test_upi_capture_is_a_no_op_confirmation_regardless_of_mock():
    adapter = UPIMockAdapter()
    request = make_request(MockControl(response="success"))
    auth = adapter.authorize(request)
    ref = auth.gateway_reference

    # Even asking for a decline/timeout on capture must not matter -- UPI
    # has no second phase to simulate failing.
    result = adapter.capture(ref, request.amount_paise, MockControl(response="decline"))
    assert result.category == OutcomeCategory.CONFIRMED_SUCCESS
    assert result.gateway_reference == ref


def test_upi_mandate_expiry_is_confirmed_failure_not_safe_to_retry():
    adapter = UPIMockAdapter()
    request = make_request(MockControl(response="expired"))
    result = adapter.authorize(request)
    assert result.category == OutcomeCategory.CONFIRMED_FAILURE
    assert result.retry_safety == RetrySafety.NOT_SAFE_OR_UNVERIFIED
    assert result.raw_provider_status == "expired"


def test_upi_mandate_expiry_also_detectable_via_check_status():
    adapter = UPIMockAdapter()
    ref = "mock-upi-ref"
    result = adapter.check_status(ref, "merchant-order-upi", MockControl(response="expired"))
    assert result.category == OutcomeCategory.CONFIRMED_FAILURE
    assert result.retry_safety == RetrySafety.NOT_SAFE_OR_UNVERIFIED
    assert result.gateway_reference == ref


# ---------------------------------------------------------------------------
# 10. void() -- Phase 5 addition
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "adapter", [RazorpayMockAdapter(), StripeMockAdapter(), PayUMockAdapter()], ids=lambda a: a.name
)
def test_void_success_and_decline_for_three_phase_gateways(adapter):
    ref = "mock-ref-for-void"
    success = adapter.void(ref, MockControl(response="success"))
    assert success.category == OutcomeCategory.CONFIRMED_SUCCESS
    assert success.gateway_reference == ref

    decline = adapter.void(ref, MockControl(response="decline"))
    assert decline.category == OutcomeCategory.CONFIRMED_FAILURE


@pytest.mark.parametrize(
    "adapter", [RazorpayMockAdapter(), StripeMockAdapter(), PayUMockAdapter()], ids=lambda a: a.name
)
def test_void_ambiguous_outcomes_are_never_confirmed(adapter):
    result = adapter.void("mock-ref", MockControl(response="timeout"))
    assert result.category == OutcomeCategory.PENDING_OR_PROCESSING


def test_upi_void_always_reports_a_confirmed_unsupported_failure_regardless_of_mock():
    adapter = UPIMockAdapter()
    ref = "mock-upi-ref"
    # Even a "success" mock instruction must not fabricate void support
    # UPI doesn't have -- this is a hard capability gap, not a simulated
    # transient condition.
    for mock_response in ["success", "decline", "timeout", None]:
        result = adapter.void(ref, MockControl(response=mock_response))
        assert result.category == OutcomeCategory.CONFIRMED_FAILURE
        assert result.retry_safety == RetrySafety.NOT_SAFE_OR_UNVERIFIED
        assert result.raw_provider_status == "void_not_supported_upi_is_single_phase"
        assert result.gateway_reference == ref
