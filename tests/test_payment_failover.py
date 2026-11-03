"""Tests for the bounded automatic cross-gateway failover feature in
app/api/payments.py (docs/payment-outcome-design-proposal.md Section 2.0's
three-condition retry gate).

All failover scenarios here drive the gateway decline via
`X-Mock-Response: decline_retryable_mock_only` -- a response value that is
explicitly MOCK-ONLY (see app/gateways/base.py's MockControl docstring and
the FAILOVER_RETRY_POLICY_VERIFIED_GATEWAYS constant). No real gateway's
ordinary "decline" ever sets RetrySafety.SAFE_TO_RETRY -- see
test_gateway_adapters.py's regression guard for that. These tests prove
the ORCHESTRATION mechanism (bounded retry, exclusion, audit trail,
idempotency, circuit-breaker attribution) works correctly when a decline
IS verified safe; they are not, and do not claim to be, evidence that any
real Razorpay/Stripe/PayU/UPI decline is actually safe to fail over on.

Uses the `client`/`db_session`/`merchant` fixtures from tests/conftest.py
(real database, rollback-per-test savepoint isolation -- see that file's
module docstring).
"""

from __future__ import annotations

import time
import uuid

import pytest
from sqlalchemy import select, text

from app.models.gateway_config import GatewayConfig
from app.models.gateway_route import GatewayRoute
from app.models.idempotency_key import IdempotencyKey
from app.models.transaction import Transaction
from app.models.transaction_state_log import TransactionStateLog
from app.services.circuit_breaker import CircuitBreakerService

circuit_breaker = CircuitBreakerService()


def payload(merchant, **overrides):
    body = {
        "merchant_order_id": "order-" + uuid.uuid4().hex,
        "amount_paise": 10000,
        "currency": "INR",
    }
    body.update(overrides)
    return body


def headers(idempotency_key=None, mock_response=None, mock_failover_response=None):
    h = {"Idempotency-Key": idempotency_key or ("idem-" + uuid.uuid4().hex)}
    if mock_response is not None:
        h["X-Mock-Response"] = mock_response
    if mock_failover_response is not None:
        h["X-Mock-Failover-Response"] = mock_failover_response
    return h


def _state_log_events(db_session, transaction_id) -> list[str]:
    # Secondary sort on the physical `ctid` system column, not `.id`
    # (`id` is a randomly-generated UUID -- see app/models/transaction_state_log.py
    # -- so it carries no insertion-order information at all). This
    # matters specifically for THIS feature: a failover's AUTH_FAILED
    # transition and the subsequent ROUTE_SELECTED/AUTH_INITIATED pair for
    # the next attempt can commit close enough together that Postgres's
    # `now()` (the `created_at` server_default, transaction-start time)
    # resolves to the identical value for more than one row -- `ctid`
    # (physical heap position) still reflects true insertion order within
    # a single, non-updated, non-vacuumed test transaction.
    rows = db_session.execute(
        select(TransactionStateLog)
        .where(TransactionStateLog.transaction_id == transaction_id)
        .order_by(TransactionStateLog.created_at, text("transaction_state_log.ctid"))
    ).scalars().all()
    return [r.event for r in rows]


def _disable(db_session, *gateways: str) -> None:
    for name in gateways:
        db_session.get(GatewayConfig, name).enabled = False
    db_session.flush()


# ---------------------------------------------------------------------------
# 1. Safe mock decline on gateway A -> gateway B succeeds
# ---------------------------------------------------------------------------


def test_safe_mock_decline_fails_over_to_second_gateway_and_succeeds(client, db_session, merchant):
    # Only razorpay (attempt 1, explicit) and upi (the only other enabled
    # gateway) are available -- the failover attempt is therefore
    # deterministically upi, with no dependency on the scoring formula.
    _disable(db_session, "stripe", "payu")

    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant, gateway="razorpay"),
        headers=headers(mock_response="decline_retryable_mock_only", mock_failover_response="success"),
    )

    assert resp.status_code == 201
    body = resp.json()
    assert body["state"] == "AUTHORISED"
    assert body["outcome_category"] == "confirmed_success"
    assert body["gateway"] == "upi"  # failed over away from razorpay (the "previously attempted gateway excluded" guarantee)
    assert body["gateway"] != "razorpay"

    txn_id = uuid.UUID(body["id"])
    assert _state_log_events(db_session, txn_id) == [
        "ROUTE_SELECTED", "AUTH_INITIATED", "AUTH_FAILED", "ROUTE_SELECTED", "AUTH_INITIATED", "AUTHORISED",
    ]

    txn = db_session.get(Transaction, txn_id)
    assert txn.state == "AUTHORISED"
    assert txn.gateway == "upi"
    assert txn.gateway_reference is not None


# ---------------------------------------------------------------------------
# 2. Two safe declines -> terminal AUTH_FAILED (attempt bound enforced)
# ---------------------------------------------------------------------------


def test_two_safe_declines_in_a_row_terminate_at_auth_failed(client, db_session, merchant):
    _disable(db_session, "stripe", "payu")
    key = "idem-" + uuid.uuid4().hex

    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant, gateway="razorpay"),
        headers=headers(key, mock_response="decline_retryable_mock_only"),  # no failover override -> same scenario twice
    )

    assert resp.status_code == 201
    body = resp.json()
    assert body["state"] == "AUTH_FAILED"
    assert body["outcome_category"] == "confirmed_failure"
    assert body["gateway"] == "upi"  # the second (and last-permitted) attempt

    txn_id = uuid.UUID(body["id"])
    # Exactly two full attempts recorded, never a third -- the bound.
    assert _state_log_events(db_session, txn_id) == [
        "ROUTE_SELECTED", "AUTH_INITIATED", "AUTH_FAILED", "ROUTE_SELECTED", "AUTH_INITIATED", "AUTH_FAILED",
    ]

    idem_row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": key})
    assert idem_row.status == "COMPLETED"


# ---------------------------------------------------------------------------
# 3. Ordinary (unsafe) decline never triggers failover -- regression guard
# ---------------------------------------------------------------------------


def test_ordinary_unsafe_decline_never_triggers_failover(client, db_session, merchant):
    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant, gateway="razorpay"),
        headers=headers(mock_response="decline"),  # the pre-existing, NOT_SAFE_OR_UNVERIFIED decline
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["state"] == "AUTH_FAILED"
    assert body["gateway"] == "razorpay"  # never left the originally-attempted gateway

    txn_id = uuid.UUID(body["id"])
    assert _state_log_events(db_session, txn_id) == ["ROUTE_SELECTED", "AUTH_INITIATED", "AUTH_FAILED"]


# ---------------------------------------------------------------------------
# 4. Ambiguous/pending outcomes never trigger failover -- the core safety
#    behavior this feature must never weaken.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mock_response", ["timeout", "server-error", "rate-limit"])
def test_ambiguous_and_pending_outcomes_never_trigger_failover(client, db_session, merchant, mock_response):
    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant, gateway="razorpay"),
        headers=headers(mock_response=mock_response),
    )
    assert resp.status_code == 202
    body = resp.json()
    assert body["state"] == "AUTH_INITIATED"  # never moved past this -- no AUTH_FAILED, no second gateway
    assert body["gateway"] == "razorpay"
    assert body["gateway_reference"] is None

    txn_id = uuid.UUID(body["id"])
    # Only the original attempt's events -- no AUTH_FAILED, no second
    # ROUTE_SELECTED. The non-transitioning GATEWAY_OUTCOME_* event is
    # logged via log_non_transition_event() with from_state == to_state
    # == AUTH_INITIATED (pre-existing behavior, unchanged by this
    # feature) -- it adds an audit entry but never a state change and
    # never a failover attempt.
    # All three mock_response values here map to the SAME outcome
    # category (PENDING_OR_PROCESSING) -- see app/gateways/base.py --
    # hence the identical event name regardless of which one was used.
    assert _state_log_events(db_session, txn_id) == [
        "ROUTE_SELECTED", "AUTH_INITIATED", "GATEWAY_OUTCOME_PENDING_OR_PROCESSING",
    ]


# ---------------------------------------------------------------------------
# 5. No eligible second gateway -> clean terminal handling, not a crash
# ---------------------------------------------------------------------------


def test_no_eligible_second_gateway_is_handled_cleanly(client, db_session, merchant):
    # Only razorpay enabled at all -- the failover routing call has
    # nothing left to select once razorpay is excluded.
    _disable(db_session, "stripe", "payu", "upi")
    key = "idem-" + uuid.uuid4().hex

    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant, gateway="razorpay"),
        headers=headers(key, mock_response="decline_retryable_mock_only"),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["state"] == "AUTH_FAILED"
    assert body["gateway"] == "razorpay"

    txn_id = uuid.UUID(body["id"])
    # No second ROUTE_SELECTED was ever attempted.
    assert _state_log_events(db_session, txn_id) == ["ROUTE_SELECTED", "AUTH_INITIATED", "AUTH_FAILED"]

    idem_row = db_session.get(IdempotencyKey, {"merchant_id": merchant.id, "key": key})
    assert idem_row.status == "COMPLETED"


# ---------------------------------------------------------------------------
# 6. PayU is excluded from failover eligibility even given a safe mock
#    decline -- condition 3 (provider-specific retry policy) is a real,
#    independent gate, not redundant with conditions 1-2.
# ---------------------------------------------------------------------------


def test_payu_decline_never_fails_over_even_with_the_safe_mock_scenario(client, db_session, merchant):
    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant, gateway="payu"),
        headers=headers(mock_response="decline_retryable_mock_only", mock_failover_response="success"),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["state"] == "AUTH_FAILED"  # not AUTHORISED -- no failover attempt was made at all
    assert body["gateway"] == "payu"

    txn_id = uuid.UUID(body["id"])
    assert _state_log_events(db_session, txn_id) == ["ROUTE_SELECTED", "AUTH_INITIATED", "AUTH_FAILED"]


# ---------------------------------------------------------------------------
# 7. Two real routing events for the same transaction, from two separate
#    GatewayRouter.select() calls, and the matching full state history --
#    proven without depending on the router's scoring formula (exactly
#    two gateways enabled; whichever wins attempt 1, the OTHER must win
#    the failover attempt).
#
#    gateway_routes itself has a PRE-EXISTING, unchanged partial unique
#    index allowing at most ONE selected=True row EVER per transaction
#    (ix_gateway_routes_one_selected_per_transaction) -- a real, structural
#    constraint discovered while implementing this feature, from an era
#    when exactly one routing decision per transaction was the only
#    possibility. Per the "no schema/migration changes" restriction, this
#    is NOT altered: the failover call still records every candidate it
#    scored (full transparency, same as the first call), but with
#    `persist_as_selected=False` (see GatewayRouter.select()'s docstring)
#    -- so gateway_routes never gets a second selected=True row, and the
#    AUTHORITATIVE record of which gateway the failover attempt actually
#    used is transaction_state_log's second ROUTE_SELECTED event, asserted
#    below.
# ---------------------------------------------------------------------------


def test_two_routing_events_and_correct_state_history(client, db_session, merchant):
    _disable(db_session, "payu", "upi")  # exactly razorpay + stripe remain

    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant),  # no explicit gateway -- routed for BOTH attempts
        headers=headers(mock_response="decline_retryable_mock_only", mock_failover_response="success"),
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["state"] == "AUTHORISED"
    txn_id = uuid.UUID(body["id"])

    log_rows = db_session.execute(
        select(TransactionStateLog)
        .where(TransactionStateLog.transaction_id == txn_id, TransactionStateLog.event == "ROUTE_SELECTED")
        .order_by(TransactionStateLog.created_at, text("transaction_state_log.ctid"))
    ).scalars().all()
    assert len(log_rows) == 2  # two distinct routing EVENTS for this one transaction
    first_gateway = log_rows[0].event_metadata["selected_gateway"]
    second_gateway = log_rows[1].event_metadata["selected_gateway"]
    assert {first_gateway, second_gateway} == {"razorpay", "stripe"}
    assert first_gateway != second_gateway  # the failover never re-selected the already-tried gateway
    assert log_rows[0].event_metadata["selection_method"] == "routed"
    assert log_rows[1].event_metadata["selection_method"] == "routed_failover"
    assert log_rows[1].event_metadata["failed_over_from"] == first_gateway
    assert body["gateway"] == second_gateway  # the final attempt's winner is the response's gateway

    # gateway_routes: both routing calls' full candidate sets are present
    # (transparency preserved), but at most one selected=True row ever,
    # per the table's own unchanged constraint -- and it belongs to
    # attempt 1, not attempt 2 (persist_as_selected=False on the failover
    # call, by design).
    route_rows = db_session.execute(
        select(GatewayRoute).where(GatewayRoute.transaction_id == txn_id)
    ).scalars().all()
    # Attempt 1 scores both candidates (razorpay+stripe); attempt 2
    # excludes attempt 1's winner, leaving exactly one candidate -- 2 + 1.
    assert len(route_rows) == 3
    selected_rows = [r for r in route_rows if r.selected]
    assert len(selected_rows) == 1
    assert selected_rows[0].gateway == first_gateway

    assert _state_log_events(db_session, txn_id) == [
        "ROUTE_SELECTED", "AUTH_INITIATED", "AUTH_FAILED", "ROUTE_SELECTED", "AUTH_INITIATED", "AUTHORISED",
    ]


# ---------------------------------------------------------------------------
# 8. Idempotency preserved throughout the entire chain -- one key, one
#    lifecycle, and a replay never re-triggers any gateway/routing work.
# ---------------------------------------------------------------------------


def test_idempotency_preserved_throughout_the_failover_chain(client, db_session, merchant):
    _disable(db_session, "stripe", "payu")
    key = "idem-" + uuid.uuid4().hex
    body_json = payload(merchant, gateway="razorpay")

    resp1 = client.post(
        "/api/v1/payments", json=body_json,
        headers=headers(key, mock_response="decline_retryable_mock_only", mock_failover_response="success"),
    )
    assert resp1.status_code == 201
    txn_id = uuid.UUID(resp1.json()["id"])

    idem_rows = db_session.execute(
        select(IdempotencyKey).where(IdempotencyKey.merchant_id == merchant.id, IdempotencyKey.key == key)
    ).scalars().all()
    assert len(idem_rows) == 1  # exactly one key for the whole chain -- never re-begun for the second attempt
    assert idem_rows[0].status == "COMPLETED"
    assert idem_rows[0].response_code == 201

    route_count_before_replay = len(
        db_session.execute(select(GatewayRoute).where(GatewayRoute.transaction_id == txn_id)).scalars().all()
    )

    # A replay with the SAME idempotency key must return the identical
    # cached response, with no new transaction, no new routing call, and
    # no new gateway call -- same guarantee this project already had,
    # now proven to survive a multi-attempt failover chain too.
    resp2 = client.post(
        "/api/v1/payments", json=body_json,
        headers=headers(key, mock_response="decline_retryable_mock_only", mock_failover_response="success"),
    )
    assert resp2.status_code == resp1.status_code
    assert resp2.json() == resp1.json()

    route_count_after_replay = len(
        db_session.execute(select(GatewayRoute).where(GatewayRoute.transaction_id == txn_id)).scalars().all()
    )
    assert route_count_after_replay == route_count_before_replay  # no new routing work happened on replay


# ---------------------------------------------------------------------------
# 9. Circuit breaker records each attempt against its OWN gateway, never
#    cross-attributed to the gateway that was tried before it.
# ---------------------------------------------------------------------------


def test_circuit_breaker_records_against_the_correct_gateway(client, db_session, merchant):
    _disable(db_session, "stripe", "payu")

    razorpay_before = circuit_breaker.get_latest_metrics(db_session, "razorpay")
    upi_before = circuit_breaker.get_latest_metrics(db_session, "upi")
    razorpay_success_before = razorpay_before.success_count if razorpay_before else 0
    upi_success_before = upi_before.success_count if upi_before else 0

    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant, gateway="razorpay"),
        headers=headers(mock_response="decline_retryable_mock_only", mock_failover_response="success"),
    )
    assert resp.status_code == 201

    razorpay_after = circuit_breaker.get_latest_metrics(db_session, "razorpay")
    upi_after = circuit_breaker.get_latest_metrics(db_session, "upi")

    # Both gateways' confirmed outcomes (decline AND success) call
    # record_success() -- a coherent answer, whichever way -- see
    # app/services/circuit_breaker.py. Each gateway's OWN count moves by
    # exactly 1 from ITS OWN baseline; neither gateway's result leaks into
    # the other's row.
    assert razorpay_after.success_count == razorpay_success_before + 1
    assert razorpay_after.failure_count == 0
    assert razorpay_after.circuit_state == "CLOSED"
    assert upi_after.success_count == upi_success_before + 1
    assert upi_after.failure_count == 0
    assert upi_after.circuit_state == "CLOSED"


# ---------------------------------------------------------------------------
# 10. Failover executes well within 2 seconds -- in this deterministic,
#     in-process, no-real-network test. See this module's own note and
#     the implementation report: this does NOT by itself prove the PDF's
#     2-second real-world target -- see docs/webhook-queue.md-style
#     honesty note in the implementation report for what a real Docker/
#     network measurement would still need to show.
# ---------------------------------------------------------------------------


def test_failover_chain_completes_in_under_two_seconds_locally(client, db_session, merchant):
    """Proves the ORCHESTRATION overhead itself (two state-machine
    transitions, one extra routing call, one extra mock adapter call, all
    in-process against a local test database) is negligible. It does NOT
    prove a real two-gateway failover against actual network calls to
    real providers would complete in 2 seconds -- that requires a real
    measurement (e.g. a Docker-based timing run), not a unit test, and
    must not be claimed as proven by this test alone.
    """
    _disable(db_session, "stripe", "payu")

    started = time.monotonic()
    resp = client.post(
        "/api/v1/payments",
        json=payload(merchant, gateway="razorpay"),
        headers=headers(mock_response="decline_retryable_mock_only", mock_failover_response="success"),
    )
    elapsed = time.monotonic() - started

    assert resp.status_code == 201
    assert resp.json()["state"] == "AUTHORISED"
    assert elapsed < 2.0, f"failover chain took {elapsed:.3f}s locally, expected well under 2s"
