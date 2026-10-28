from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import DATABASE_URL

# Pool sizing (diagnosed under real concurrent load -- see
# docs/performance-diagnosis.md for the full investigation and the
# diagnostic script that reproduced the failure before this fix and
# confirmed it after): SQLAlchemy's unconfigured defaults are pool_size=5,
# max_overflow=10 (15 connections total per process). Each request holds
# its one checked-out connection for its ENTIRE lifetime (this project's
# FastAPI dependency pattern: one Session per request, closed only when
# the request ends), so under concurrent load beyond ~15 simultaneous
# in-flight requests, every further request queues for a connection and
# the DEFAULT 15 is far too small for the PDF's 100-concurrent-request
# target.
#
# pool_size=20, max_overflow=20 (40 connections per process) is sized
# against two real constraints, not picked arbitrarily:
#   - PostgreSQL's own `max_connections` -- docker-compose.yml's postgres
#     service raises this from Postgres's default (100) to 200 (see that
#     file's comment for why: a follow-up finding, under a REAL k6 run,
#     that this project's own 4-workers x 40-connections-each arithmetic
#     has a 160-connection worst case that doesn't fit under 100 after
#     all -- see docs/performance-diagnosis-p95.md Section 4). 200 leaves
#     real headroom above that 160 worst case for admin/superuser
#     connections and any other client (pgAdmin, the reconciliation job).
#   - The number of application WORKER PROCESSES this deployment runs.
#     docker-compose.yml's uvicorn command runs 4 worker processes
#     (matching the PDF B4.1 test VM's 4 vCPUs -- see that file's comment)
#     -- each gets its OWN engine/pool (SQLAlchemy engines are created at
#     module import time, once per process), so the real total ceiling is
#     4 * 40 = 160 connections if every worker were simultaneously
#     saturated -- now safely under max_connections=200. max_overflow is
#     still intentionally bounded (not "blindly increase the pool size,"
#     this project's own explicit instruction) -- a worker hitting its
#     overflow ceiling and queuing, rather than claiming unlimited
#     connections, remains the correct failure mode; only the Postgres
#     side of the equation was raised, specifically because real load
#     testing showed the 100 default didn't leave the margin the original
#     arithmetic assumed. See docs/performance-diagnosis.md (the original
#     pool-exhaustion fix) and docs/performance-diagnosis-p95.md (this
#     follow-up) for the full history.
engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_size=20, max_overflow=20)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency: yields a request-scoped Session, always closed
    afterward. Does not open a transaction itself -- application code
    (e.g. TransactionStateMachine.transition(), IdempotencyService) is
    responsible for its own commit/rollback boundaries, same as the
    existing test fixtures already assume.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
