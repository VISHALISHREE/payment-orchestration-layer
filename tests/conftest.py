"""Shared pytest fixtures for tests that talk to the real `payment_orchestration`
database.

Isolation strategy: each test runs inside an outer database transaction
that is opened before the test and rolled back after it. The Session is
bound to that single connection with join_transaction_mode="create_savepoint",
so application code calling session.commit() (as app/services/state_machine.py
does) only releases a SAVEPOINT internally — nothing is ever visible outside
the test, and the final rollback erases it completely. This means these
tests exercise the real database and the real audit-log trigger, while
leaving zero permanent data behind.

Exception: the dedicated concurrency test in test_state_machine.py cannot
use this fixture, because two independent connections need to see each
other's committed rows to test real row-level locking. See the comment on
that test for why it intentionally leaves a small amount of permanent,
clearly-labeled data behind.
"""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.session import engine, get_db
from app.main import app
from app.models.merchant import Merchant
from app.models.transaction import Transaction


@pytest.fixture
def db_connection():
    connection = engine.connect()
    transaction = connection.begin()
    try:
        yield connection
    finally:
        transaction.rollback()
        connection.close()


@pytest.fixture
def db_session(db_connection):
    session = Session(bind=db_connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def merchant(db_session) -> Merchant:
    m = Merchant(
        name="Test Merchant (rolled back)",
        api_key_hash="test-hash-" + uuid.uuid4().hex,
    )
    db_session.add(m)
    db_session.flush()
    return m


@pytest.fixture
def make_transaction(db_session, merchant):
    """Factory fixture: make_transaction(state="CREATED") -> Transaction"""

    def _make(state: str = "CREATED", **overrides) -> Transaction:
        defaults = dict(
            merchant_id=merchant.id,
            merchant_order_id="test-order-" + uuid.uuid4().hex,
            amount_paise=10000,
            currency="INR",
            state=state,
        )
        defaults.update(overrides)
        txn = Transaction(**defaults)
        db_session.add(txn)
        db_session.flush()
        return txn

    return _make


@pytest.fixture
def client(db_session):
    """A TestClient whose requests run inside THIS test's own
    rollback-per-test savepoint (see module docstring), via FastAPI's
    dependency_overrides -- not a separate, really-committed connection.
    Without this override, a request's app.db.session.get_db() would open
    a brand new connection that can't see this test's uncommitted
    `merchant`/`make_transaction` fixture rows at all (Postgres
    transaction isolation), making API tests impossible to write safely
    against real fixture data.
    """

    def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_db, None)
