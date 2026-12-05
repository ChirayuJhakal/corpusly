import uuid

import pytest
from fastapi.testclient import TestClient

# Sequential tests only: TestClient sends one request at a time, so the
# check-then-insert race in debit can't show up here. scripts/ measures that.


def _create_workspace(client: TestClient, name: str = "ledger_workspace") -> str:
    response = client.post("/workspaces", json={"workspace_name": name})
    assert response.status_code == 200
    return response.json()["workspace"]["workspace_id"]


def _balance(client: TestClient, workspace_id: str) -> int:
    response = client.get(f"/workspaces/{workspace_id}/balance")
    assert response.status_code == 200
    return response.json()["workspace_credit_balance"]


def test_balance_of_new_workspace_is_zero(client: TestClient):
    # SUM over zero rows is NULL; COALESCE + int() must turn it into 0.
    workspace_id = _create_workspace(client)
    assert _balance(client, workspace_id) == 0


def test_grant_then_debit(client: TestClient):
    workspace_id = _create_workspace(client)

    response = client.post(f"/workspaces/{workspace_id}/credits", json={"amount": 100})
    assert response.status_code == 200
    entry = response.json()["credit_entry"]
    assert (entry["entry_type"], entry["amount"]) == ("grant", 100)

    response = client.post(f"/workspaces/{workspace_id}/debits", json={"amount": 30})
    assert response.status_code == 200
    entry = response.json()["debit_entry"]
    assert (entry["entry_type"], entry["amount"]) == ("debit", -30)

    assert _balance(client, workspace_id) == 70


def test_debit_more_than_balance_is_refused_and_writes_nothing(client: TestClient):
    workspace_id = _create_workspace(client)
    client.post(f"/workspaces/{workspace_id}/credits", json={"amount": 50})

    response = client.post(f"/workspaces/{workspace_id}/debits", json={"amount": 51})
    assert response.status_code == 409
    assert "has 50 credits" in response.json()["detail"]

    # A 409 alone doesn't prove the INSERT didn't happen; the balance does.
    assert _balance(client, workspace_id) == 50

    # Exactly the balance is allowed: the check is <, not <=.
    response = client.post(f"/workspaces/{workspace_id}/debits", json={"amount": 50})
    assert response.status_code == 200
    assert _balance(client, workspace_id) == 0


@pytest.mark.parametrize("path", ["credits", "debits"])
@pytest.mark.parametrize("amount", [0, -5])
def test_non_positive_amount_is_422(client: TestClient, path: str, amount: int):
    workspace_id = _create_workspace(client)
    response = client.post(f"/workspaces/{workspace_id}/{path}", json={"amount": amount})
    assert response.status_code == 422
    assert _balance(client, workspace_id) == 0


@pytest.mark.parametrize(
    ("method", "path"),
    [("get", "balance"), ("post", "credits"), ("post", "debits")],
)
def test_unknown_workspace_is_404(client: TestClient, method: str, path: str):
    unknown_id = uuid.uuid4()
    kwargs = {"json": {"amount": 10}} if method == "post" else {}
    response = getattr(client, method)(f"/workspaces/{unknown_id}/{path}", **kwargs)
    assert response.status_code == 404


def test_ledgers_are_scoped_to_their_workspace(client: TestClient):
    # Guards the cross-join bug from review: the balance must SUM only this workspace's rows.
    workspace_a = _create_workspace(client, "ledger_a")
    workspace_b = _create_workspace(client, "ledger_b")
    client.post(f"/workspaces/{workspace_a}/credits", json={"amount": 100})

    assert _balance(client, workspace_b) == 0
    response = client.post(f"/workspaces/{workspace_b}/debits", json={"amount": 10})
    assert response.status_code == 409
