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
#   - PostgreSQL's own `max_connections` (confirmed via `SHOW
#     max_connections` against this project's actual database: 100,
#     Postgres's own default). Reserving headroom for Postgres's own
#     admin/superuser connections and any other client (pgAdmin, the
#     reconciliation job, a future second app instance) means a single
#     process should not claim anywhere near all 100.
#   - The number of application WORKER PROCESSES this deployment runs.
#     docker-compose.yml's uvicorn command now runs 4 worker processes
#     (matching the PDF B4.1 test VM's 4 vCPUs -- see that file's comment)
#     -- each gets its OWN engine/pool (SQLAlchemy engines are created at
#     module import time, once per process), so the real total ceiling is
#     4 * 40 = 160 connections if every worker were simultaneously
#     saturated. That exceeds max_connections=100 in the worst case, so
#     max_overflow is intentionally NOT pushed any higher -- a worker
#     hitting its overflow ceiling and queuing (rather than every worker
#     being able to claim an unbounded number of connections) is the
#     correct, bounded failure mode here, not "blindly increase the pool
#     size" (this project's own explicit instruction not to do that).
#     See docs/performance-diagnosis.md Section 4 for the arithmetic and
#     why 40/process was chosen over a larger number.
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
