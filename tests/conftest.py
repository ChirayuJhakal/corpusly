import os

os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://corpusly@localhost:5432/corpusly_test"
)
# Redis database 15 for tests; dev uses 0. clean_tables flushes it before each test.
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")
os.environ["CELERY_BROKER_URL"] = 'memory://'

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from alembic import command
from corpusly.database import engine
from corpusly.main import app
from corpusly.redis_client import redis_client

cfg = Config("alembic.ini")

@pytest.fixture(scope='session', autouse=True)
def test_database():
    # settings.database_url is what the app will actually connect to, so guard that.
    with engine.begin() as conn:
        db_name = conn.execute(text("SELECT current_database();")).scalar_one()
        if db_name != "corpusly_test":
            pytest.exit(f"refusing to run: tests would wipe database {db_name!r}", returncode=1)
        # Rebuild the schema once per run, so tests never depend on leftover state.
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))

    command.upgrade(cfg, "head")


@pytest.fixture(autouse=True)
def clean_tables(test_database):
    # Before each test, not after: a crashed test can't leak rows into the next one,
    # and a failing test leaves its rows behind to inspect in psql.
    # All tables in one statement: the FKs to workspaces won't let it be truncated alone.
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE chunks, members, users, ledger_entries, documents, workspaces;"))
    # The cache must be emptied with the tables, or a test reads balances cached by
    # an earlier one. Same guard as the database: never flush anything but db 15.
    db = redis_client.connection_pool.connection_kwargs.get("db")
    if db != 15:
        pytest.exit(f"refusing to run: tests would flush redis db {db!r}", returncode=1)
    redis_client.flushdb()


@pytest.fixture(scope='session')
def client():

    with TestClient(app) as c:
        yield c


PASSWORD = "correct horse battery staple"


@pytest.fixture
def make_user(client):
    """Sign up and log in a user; return their Authorization header."""

    def _make(email: str) -> dict[str, str]:
        response = client.post("/auth/signup", json={"email": email, "password": PASSWORD})
        assert response.status_code == 200, response.text
        response = client.post("/auth/login", json={"email": email, "password": PASSWORD})
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    return _make


def _client_as(headers: dict[str, str]):
    # A client that sends this user's token on every request. A new one per test:
    # setting headers on the shared session client would leak into other tests.
    c = TestClient(app, headers=headers)
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def alice(make_user):
    """A logged-in client. Owns every workspace it creates."""
    yield from _client_as(make_user("alice@example.com"))


@pytest.fixture
def bob(make_user):
    """A second logged-in client, for cross-tenant and role tests."""
    yield from _client_as(make_user("bob@example.com"))
