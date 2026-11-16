import os

os.environ["DATABASE_URL"] = 'postgresql+psycopg://corpusly@localhost:5432/corpusly_test'
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from corpusly.config import settings
from corpusly.main import app

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "db" / "schema.sql"


@pytest.fixture(scope='session', autouse=True)
def test_database():
    # settings.database_url is what the app will actually connect to, so guard that.
    with psycopg.connect(settings.database_url) as conn:
        db_name = conn.execute("SELECT current_database();").fetchone()[0]
        if db_name != "corpusly_test":
            pytest.exit(f"refusing to run: tests would wipe database {db_name!r}", returncode=1)
        # Rebuild the schema once per run, so tests never depend on leftover state.
        conn.execute(SCHEMA_PATH.read_text())


@pytest.fixture(autouse=True)
def clean_tables(test_database):
    # Before each test, not after: a crashed test can't leak rows into the next one,
    # and a failing test leaves its rows behind to inspect in psql.
    # Both tables in one statement: the FK won't let workspaces be truncated alone.
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("TRUNCATE documents, workspaces;")


@pytest.fixture(scope='session')
def client():

    with TestClient(app) as c:
        yield c
