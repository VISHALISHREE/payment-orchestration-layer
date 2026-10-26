from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import DATABASE_URL

engine = create_engine(DATABASE_URL, pool_pre_ping=True)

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
