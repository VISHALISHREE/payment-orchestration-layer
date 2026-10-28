"""Regression test for the commit-batching performance fix diagnosed in
docs/performance-diagnosis-p95.md.

POST /api/v1/payments originally issued 6 separate `session.commit()`
calls on the happy path (idempotency begin, ROUTE_SELECTED,
AUTH_INITIATED, circuit breaker record, final state transition,
idempotency complete) -- each one a synchronous WAL fsync under
PostgreSQL's default `synchronous_commit=on`, confirmed (via a real
Docker + k6 diagnostic, not a guess) to be the dominant cost behind a
1.7s p95 under 100 concurrent virtual users. The fix batches the two
pre-gateway-call transitions into one commit, and the three post-gateway
writes (circuit breaker, final transition, idempotency complete) into
another, without changing what is ever safe to be true about the data --
see app/api/payments.py's module docstring and the `commit` parameter
docstrings on TransactionStateMachine.transition(),
CircuitBreakerService.record_success()/record_failure(), and
IdempotencyService.complete() for the full safety reasoning.

This test can't measure wall-clock latency meaningfully against the
test suite's rollback-per-test Postgres (no real network/fsync cost
difference is visible against a local SAVEPOINT-based session) -- what it
CAN cheaply guard, every time the suite runs, is that nobody
accidentally reverts one of these `commit=False` call sites back to
`commit=True` (the default) during an unrelated refactor, silently
reintroducing the 6-commits-per-request pattern this fix removed.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from tests.test_payments_api import headers, payload


def test_confirmed_success_path_issues_at_most_three_commits(client, db_session, merchant, monkeypatch):
    commit_count = 0
    real_commit = Session.commit

    def _counting_commit(self, *args, **kwargs):
        nonlocal commit_count
        commit_count += 1
        return real_commit(self, *args, **kwargs)

    monkeypatch.setattr(Session, "commit", _counting_commit)

    resp = client.post(
        "/api/v1/payments", json=payload(merchant), headers=headers(mock_response="success")
    )
    assert resp.status_code == 201

    # Originally 6 (begin, ROUTE_SELECTED, AUTH_INITIATED, circuit breaker,
    # AUTHORISED, idempotency complete) -- now 3 (begin, the two pre-gateway
    # transitions batched together, the three post-gateway writes batched
    # together). Asserting "<= 3," not "== 3," so a FUTURE deliberate
    # reduction doesn't fail this test for no reason -- but "> 3" means the
    # batching regressed.
    assert commit_count <= 3, (
        f"POST /api/v1/payments issued {commit_count} commits for a CONFIRMED_SUCCESS "
        "outcome, more than the 3 this batching fix established -- see "
        "docs/performance-diagnosis-p95.md. Check for an accidentally-reverted "
        "commit=False call site in app/api/payments.py."
    )


def test_confirmed_failure_path_issues_at_most_three_commits(client, db_session, merchant, monkeypatch):
    commit_count = 0
    real_commit = Session.commit

    def _counting_commit(self, *args, **kwargs):
        nonlocal commit_count
        commit_count += 1
        return real_commit(self, *args, **kwargs)

    monkeypatch.setattr(Session, "commit", _counting_commit)

    resp = client.post(
        "/api/v1/payments", json=payload(merchant), headers=headers(mock_response="decline")
    )
    assert resp.status_code == 201
    assert resp.json()["outcome_category"] == "confirmed_failure"

    assert commit_count <= 3, (
        f"POST /api/v1/payments issued {commit_count} commits for a CONFIRMED_FAILURE "
        "outcome, more than the 3 this batching fix established -- see "
        "docs/performance-diagnosis-p95.md."
    )


def test_pending_outcome_path_issues_at_most_three_commits(client, db_session, merchant, monkeypatch):
    commit_count = 0
    real_commit = Session.commit

    def _counting_commit(self, *args, **kwargs):
        nonlocal commit_count
        commit_count += 1
        return real_commit(self, *args, **kwargs)

    monkeypatch.setattr(Session, "commit", _counting_commit)

    resp = client.post(
        "/api/v1/payments", json=payload(merchant), headers=headers(mock_response="timeout")
    )
    assert resp.status_code == 202
    assert resp.json()["outcome_category"] == "pending_or_processing"

    # Originally 5 (begin, ROUTE_SELECTED, AUTH_INITIATED, circuit breaker
    # failure, log_non_transition_event) -- now 3.
    assert commit_count <= 3, (
        f"POST /api/v1/payments issued {commit_count} commits for a PENDING_OR_PROCESSING "
        "outcome, more than the 3 this batching fix established -- see "
        "docs/performance-diagnosis-p95.md."
    )
