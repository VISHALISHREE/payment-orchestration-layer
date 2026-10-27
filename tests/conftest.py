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

from app.core.auth import hash_api_key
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


def make_merchant_with_key(db_session, name: str = "Test Merchant (rolled back)") -> Merchant:
    """Creates a Merchant with a REAL raw API key + matching sha256 hash
    (app/core/auth.py's hash_api_key -- the same function the auth
    dependency verifies against), not just an opaque "hash-looking" string.
    The raw key is stashed on the instance as `.raw_api_key` (a plain
    Python attribute, not a mapped column -- never persisted) purely for
    test convenience, so a test can build an `Authorization: Bearer
    <raw_api_key>` header for ANY merchant it creates, not just the default
    `merchant` fixture's identity (see `client` fixture below, and
    test_fs_scenarios.py's FS-13 test for a second-merchant example).
    """
    raw_key = "test-key-" + uuid.uuid4().hex
    m = Merchant(name=name, api_key_hash=hash_api_key(raw_key))
    db_session.add(m)
    db_session.flush()
    m.raw_api_key = raw_key
    return m


@pytest.fixture
def merchant(db_session) -> Merchant:
    return make_merchant_with_key(db_session)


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
def client(db_session, merchant):
    """A TestClient whose requests run inside THIS test's own
    rollback-per-test savepoint (see module docstring), via FastAPI's
    dependency_overrides -- not a separate, really-committed connection.
    Without this override, a request's app.db.session.get_db() would open
    a brand new connection that can't see this test's uncommitted
    `merchant`/`make_transaction` fixture rows at all (Postgres
    transaction isolation), making API tests impossible to write safely
    against real fixture data.

    Also sets a default `Authorization: Bearer <merchant.raw_api_key>`
    header (httpx merges a Client's default headers with any per-call
    `headers=` a test passes, so existing tests that only override
    Idempotency-Key/X-Mock-* per call keep authenticating as `merchant`
    with no changes needed). A test that needs to act as a DIFFERENT
    merchant overrides Authorization explicitly for that one call -- see
    test_fs_scenarios.py's FS-13 test.
    """

    def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    try:
        yield TestClient(app, headers={"Authorization": f"Bearer {merchant.raw_api_key}"})
    finally:
        app.dependency_overrides.pop(get_db, None)
