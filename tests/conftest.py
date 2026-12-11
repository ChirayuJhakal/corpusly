import os

os.environ["DATABASE_URL"] = 'postgresql+psycopg://corpusly@localhost:5432/corpusly_test'

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

from alembic import command
from corpusly.database import engine
from corpusly.main import app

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
        conn.execute(text("TRUNCATE members, users, ledger_entries, documents, workspaces;"))


@pytest.fixture(scope='session')
def client():

    with TestClient(app) as c:
        yield c
