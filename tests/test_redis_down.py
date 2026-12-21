"""Redis is a soft dependency: with it down, every route still answers correctly.

`redis_down` swaps in a real client pointed at a closed port, so every Redis call
raises ConnectionError, the same as a stopped Redis.
"""

import logging
import uuid

import pytest
from fastapi.testclient import TestClient
from redis import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from corpusly import dependencies, main
from corpusly.cache.keys import balance_key
from corpusly.dependencies import get_redis_client
from corpusly.main import app
from corpusly.redis_client import redis_client
from corpusly.repositories import ledger as ledger_repository
from corpusly.security.rate_limit import EMAIL_TRY_LIMIT

PASSWORD = "correct horse battery staple"


@pytest.fixture
def broken_redis() -> Redis:
    # Port 1: nothing listens, so the connection is refused at once. Same settings as
    # the app's client (redis_client.py), retries off included.
    return Redis(
        host="127.0.0.1",
        port=1,
        socket_timeout=0.25,
        socket_connect_timeout=0.25,
        retry=Retry(NoBackoff(), retries=0),
    )


@pytest.fixture
def redis_down(broken_redis: Redis, monkeypatch: pytest.MonkeyPatch):
    # Both ways the app reaches Redis: the dependency (cache, rate limiter) and the
    # module-level client that get_session's post-commit cleanup uses.
    app.dependency_overrides[get_redis_client] = lambda: broken_redis
    monkeypatch.setattr(dependencies, "redis_client", broken_redis)
    monkeypatch.setattr(ledger_repository, "redis_client", broken_redis)
    yield
    app.dependency_overrides.pop(get_redis_client, None)


def _workspace_with_credits(client: TestClient, amount: int) -> str:
    response = client.post("/workspaces/", json={"workspace_name": f"down-{uuid.uuid4().hex[:6]}"})
    workspace_id = response.json()["workspace"]["workspace_id"]
    assert client.post(f"/workspaces/{workspace_id}/credits", json={"amount": amount}).status_code == 200
    return workspace_id


def _balance(client: TestClient, workspace_id: str):
    return client.get(f"/workspaces/{workspace_id}/balance")


def _debit(client: TestClient, workspace_id: str, amount: int):
    return client.post(
        f"/workspaces/{workspace_id}/debits",
        json={"amount": amount},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )


def test_balance_falls_back_to_sum(alice: TestClient, redis_down, caplog: pytest.LogCaptureFixture):
    with caplog.at_level(logging.WARNING):
        workspace_id = _workspace_with_credits(alice, 100)
        response = _balance(alice, workspace_id)
    assert response.status_code == 200
    assert response.json()["workspace_credit_balance"] == 100
    assert "balance cache read failed" in caplog.text


def test_committed_writes_are_not_reported_as_errors(alice: TestClient, redis_down):
    # Before the fix: both returned 500 after committing, and a client retrying the
    # credit was granted twice.
    workspace_id = _workspace_with_credits(alice, 100)
    assert _debit(alice, workspace_id, 30).status_code == 200
    assert alice.post(f"/workspaces/{workspace_id}/credits", json={"amount": 5}).status_code == 200
    assert _balance(alice, workspace_id).json()["workspace_credit_balance"] == 75


def test_failed_invalidation_leaves_the_cache_stale_until_ttl(
    alice: TestClient, broken_redis: Redis, monkeypatch: pytest.MonkeyPatch
):
    # The cost of failing open on the delete, pinned down: Redis is up for the read
    # (cached 100), down only for the post-commit delete, then back.
    workspace_id = _workspace_with_credits(alice, 100)
    assert _balance(alice, workspace_id).json()["workspace_credit_balance"] == 100

    monkeypatch.setattr(dependencies, "redis_client", broken_redis)

    monkeypatch.setattr(ledger_repository, "redis_client", broken_redis)
    assert _debit(alice, workspace_id, 30).status_code == 200
    monkeypatch.undo()

    assert _balance(alice, workspace_id).json()["workspace_credit_balance"] == 100  # stale
    assert 0 < redis_client.ttl(balance_key(uuid.UUID(workspace_id))) <= 60  # bounded


def test_login_works_without_a_limit(client: TestClient, redis_down, caplog: pytest.LogCaptureFixture):
    email = "alice@example.com"
    assert client.post("/auth/signup", json={"email": email, "password": PASSWORD}).status_code == 200

    with caplog.at_level(logging.WARNING):
        statuses = [
            client.post("/auth/login", json={"email": email, "password": "wrong"}).status_code
            for _ in range(EMAIL_TRY_LIMIT + 1)
        ]
    assert statuses == [401] * (EMAIL_TRY_LIMIT + 1)  # fail open: no 429
    assert "login rate limit unavailable" in caplog.text
    assert client.post("/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200


def test_app_starts_without_redis(
    broken_redis: Redis, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    monkeypatch.setattr(main, "redis_client", broken_redis)
    with caplog.at_level(logging.WARNING), TestClient(app) as c:
        assert c.get("/health").status_code == 200
    assert "redis unreachable at startup" in caplog.text
