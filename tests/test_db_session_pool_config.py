"""Regression test for the connection-pool-exhaustion bug diagnosed and
fixed in docs/performance-diagnosis.md.

SQLAlchemy's unconfigured defaults (pool_size=5, max_overflow=10 -- 15
connections per process) were confirmed, via a real concurrent-load
diagnostic, to be far too small for the PDF's 100-concurrent-request
target: every request holds one connection for its entire lifetime (see
app/db/session.py's module docstring), so anything beyond ~15 simultaneous
in-flight requests queues, and under SUSTAINED load that queue doesn't
drain, producing the reported 76% failure rate.

This test can't re-run the full concurrent-load diagnostic (too slow for
the regular suite, and it needs a really-committing server+connection, not
the test suite's rollback fixtures -- see docs/performance-diagnosis.md
Section 2 for why). What it CAN cheaply guard against is someone reverting
app/db/session.py's engine construction back to the unconfigured
defaults (e.g. during an unrelated refactor) without noticing -- that
regression would silently reintroduce the exact bug this file documents.
"""

from __future__ import annotations

from app.db.session import engine

# The exact numbers (20/20) are documented, reasoned values from
# docs/performance-diagnosis.md Section 4 -- this asserts "at least as
# generous as that," not an exact pin, so a future deliberate increase
# doesn't fail this test for no reason.
_MINIMUM_POOL_SIZE = 20
_MINIMUM_MAX_OVERFLOW = 20
_LIBRARY_DEFAULT_POOL_SIZE = 5  # SQLAlchemy's own unconfigured default
_LIBRARY_DEFAULT_MAX_OVERFLOW = 10  # SQLAlchemy's own unconfigured default


def test_engine_pool_is_not_left_at_sqlalchemy_defaults():
    assert engine.pool.size() >= _MINIMUM_POOL_SIZE, (
        f"engine pool_size is {engine.pool.size()}, at or below SQLAlchemy's own "
        f"unconfigured default of {_LIBRARY_DEFAULT_POOL_SIZE} -- this is the exact "
        "connection-pool-exhaustion bug from docs/performance-diagnosis.md. "
        "pool_size must be explicitly configured in app/db/session.py."
    )
    assert engine.pool._max_overflow >= _MINIMUM_MAX_OVERFLOW, (
        f"engine max_overflow is {engine.pool._max_overflow}, at or below SQLAlchemy's "
        f"own unconfigured default of {_LIBRARY_DEFAULT_MAX_OVERFLOW} -- see "
        "docs/performance-diagnosis.md."
    )
    # Sanity bound in the other direction too -- catches someone "fixing"
    # this by setting an enormous number without considering PostgreSQL's
    # own max_connections (the project's own documented mistake to avoid,
    # see docs/performance-diagnosis.md Section 4's reasoning).
    total_per_process = engine.pool.size() + engine.pool._max_overflow
    assert total_per_process <= 80, (
        f"engine pool allows {total_per_process} connections per process, which is "
        "unreasonably large relative to PostgreSQL's default max_connections=100 "
        "once multiple worker processes are considered (docker-compose.yml runs 4) "
        "-- see docs/performance-diagnosis.md Section 4 for the sizing rationale."
    )
