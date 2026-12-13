"""Cross-tenant isolation: Alice attacks Bob's document.

Two layers protect a document, and each stops a different request:
- the membership check (require_role) stops Alice using Bob's workspace_id;
- the repository's WHERE workspace_id = ... stops Alice putting Bob's document_id
  under her own workspace_id, where the membership check passes.

Measured by removing each layer in turn (see docs/progress.md, stage 6):
without the repository filter, own-ws + Bob's doc returned 200 with Bob's document;
without the membership check, Bob's ws + Bob's doc did.
"""

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def setup(alice: TestClient, bob: TestClient) -> dict[str, str]:
    alice_ws = alice.post("/workspaces", json={"workspace_name": "alice-ws"}).json()
    bob_ws = bob.post("/workspaces", json={"workspace_name": "bob-ws"}).json()
    alice_ws_id = alice_ws["workspace"]["workspace_id"]
    bob_ws_id = bob_ws["workspace"]["workspace_id"]
    bob_doc = bob.post(f"/workspaces/{bob_ws_id}/documents/", json={"document_name": "bob-secret"})
    return {
        "alice_ws": alice_ws_id,
        "bob_ws": bob_ws_id,
        "bob_doc": bob_doc.json()["document"]["document_id"],
    }


# Both URL shapes an attacker can build: her own workspace (membership passes, so
# only the repository filter stands), and the victim's (membership must stop it).
URL_SHAPES = {
    "own-workspace": "/workspaces/{alice_ws}/documents/{bob_doc}",
    "victims-workspace": "/workspaces/{bob_ws}/documents/{bob_doc}",
}


@pytest.mark.parametrize("shape", URL_SHAPES)
def test_alice_cannot_read_bobs_document(alice: TestClient, setup: dict, shape: str):
    response = alice.get(URL_SHAPES[shape].format(**setup))
    assert response.status_code == 404
    assert "bob-secret" not in response.text


@pytest.mark.parametrize("shape", URL_SHAPES)
def test_alice_cannot_rename_bobs_document(
    alice: TestClient, bob: TestClient, setup: dict, shape: str
):
    response = alice.patch(URL_SHAPES[shape].format(**setup), json={"document_name": "pwned"})
    assert response.status_code == 404
    # A 404 alone doesn't prove nothing was written; Bob's copy does.
    bobs = bob.get(f"/workspaces/{setup['bob_ws']}/documents/{setup['bob_doc']}")
    assert bobs.json()["document"]["document_name"] == "bob-secret"


def test_bobs_document_is_not_listed_in_alices_workspace(alice: TestClient, setup: dict):
    response = alice.get(f"/workspaces/{setup['alice_ws']}/documents/")
    assert response.status_code == 200
    assert response.json()["documents"] == []


def test_bob_still_sees_his_document(bob: TestClient, setup: dict):
    # Guards the tests above against passing because the document was never created.
    response = bob.get(f"/workspaces/{setup['bob_ws']}/documents/{setup['bob_doc']}")
    assert response.status_code == 200
    assert response.json()["document"]["document_name"] == "bob-secret"
