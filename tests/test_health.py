import uuid

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from corpusly import health
from corpusly.database import engine
from corpusly.repositories.health import HealthRepository


def test_ready_when_database_is_at_the_latest_migration(client: TestClient):
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["checks"]["database"] == "ok"


def test_not_ready_when_the_schema_is_behind(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(health, "expected_revision", lambda: "a-newer-revision")
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "unavailable"
    assert "expected a-newer-revision" in response.json()["problems"][0]


def test_not_ready_when_the_database_is_down(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    def down(self):
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(HealthRepository, "schema_revision", down)
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable: Exception"


def test_cache_down_is_degraded_not_unavailable(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    def down():
        raise RedisConnectionError("refused")

    monkeypatch.setattr(health.redis_client, "ping", down)
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"
    assert response.json()["checks"]["cache"] == "unavailable"


def test_a_stuck_pending_document_is_reported(alice: TestClient, client: TestClient):
    ws = alice.post("/workspaces/", json={"workspace_name": f"h-{uuid.uuid4().hex[:6]}"}).json()["workspace"]["workspace_id"]
    alice.post(f"/workspaces/{ws}/documents/", json={"document_name": "d", "content": "abc"})
    with engine.begin() as conn:
        conn.execute(text("UPDATE documents SET created_at = now() - interval '2 hours'"))

    body = client.get("/health/ready").json()
    assert body["status"] == "degraded"
    assert body["checks"]["pending_documents"] == 1
    assert body["checks"]["oldest_pending_seconds"] >= 7200
    assert "pending for" in body["problems"][0]
