"""GET /balance is cached in Redis; grants and debits delete the key after commit.

conftest points the app at Redis db 15 and flushes it before each test.
"""

import uuid

from fastapi.testclient import TestClient

from corpusly.cache.balance import BALANCE_TTL_SECONDS
from corpusly.cache.keys import balance_key
from corpusly.redis_client import redis_client


def _create_workspace(alice: TestClient) -> str:
    response = alice.post("/workspaces", json={"workspace_name": "cache_workspace"})
    assert response.status_code == 200
    return response.json()["workspace"]["workspace_id"]


def _balance(alice: TestClient, workspace_id: str) -> int:
    response = alice.get(f"/workspaces/{workspace_id}/balance")
    assert response.status_code == 200
    return response.json()["workspace_credit_balance"]


def _grant(alice: TestClient, workspace_id: str, amount: int) -> None:
    response = alice.post(f"/workspaces/{workspace_id}/credits", json={"amount": amount})
    assert response.status_code == 200


def _debit(alice: TestClient, workspace_id: str, amount: int):
    return alice.post(
        f"/workspaces/{workspace_id}/debits",
        json={"amount": amount},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )


def test_balance_read_is_cached_with_a_ttl(alice: TestClient):
    # Without this, the invalidation tests below would pass with no cache at all.
    workspace_id = _create_workspace(alice)
    _grant(alice, workspace_id, 100)
    key = balance_key(uuid.UUID(workspace_id))
    assert redis_client.get(key) is None

    assert _balance(alice, workspace_id) == 100
    assert redis_client.get(key) == "100"
    assert 0 < redis_client.ttl(key) <= BALANCE_TTL_SECONDS


def test_grant_invalidates_the_cached_balance(alice: TestClient):
    workspace_id = _create_workspace(alice)
    _grant(alice, workspace_id, 100)
    assert _balance(alice, workspace_id) == 100  # now cached

    _grant(alice, workspace_id, 25)
    assert redis_client.get(balance_key(uuid.UUID(workspace_id))) is None
    assert _balance(alice, workspace_id) == 125


def test_debit_invalidates_the_cached_balance(alice: TestClient):
    workspace_id = _create_workspace(alice)
    _grant(alice, workspace_id, 100)
    assert _balance(alice, workspace_id) == 100  # now cached

    assert _debit(alice, workspace_id, 30).status_code == 200
    assert redis_client.get(balance_key(uuid.UUID(workspace_id))) is None
    assert _balance(alice, workspace_id) == 70


def test_refused_debit_keeps_the_cache(alice: TestClient):
    # Refused = rolled back, nothing changed: the cached value is still right.
    workspace_id = _create_workspace(alice)
    _grant(alice, workspace_id, 50)
    assert _balance(alice, workspace_id) == 50  # now cached

    assert _debit(alice, workspace_id, 51).status_code == 409
    assert redis_client.get(balance_key(uuid.UUID(workspace_id))) == "50"
    assert _balance(alice, workspace_id) == 50


def test_debit_never_reads_the_cache(alice: TestClient):
    # The invariant: debit checks funds with a fresh SUM under the lock. Plant a wrong
    # (too high) balance in the cache; a debit that trusted it would overdraw.
    workspace_id = _create_workspace(alice)
    _grant(alice, workspace_id, 10)
    redis_client.set(balance_key(uuid.UUID(workspace_id)), 1_000_000)

    response = _debit(alice, workspace_id, 500)
    assert response.status_code == 409
    assert "has 10 credits" in response.json()["detail"]
