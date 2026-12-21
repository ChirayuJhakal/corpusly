import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from corpusly.database import engine
from corpusly.dependencies import require_role
from corpusly.models.members import MembersRoleEnum
from corpusly.schemas.auth import UserRecord


def _user_id(user: TestClient) -> str:
    return user.get("/auth/me").json()["user_id"]


def _workspace(user: TestClient, name: str) -> str:
    response = user.post("/workspaces", json={"workspace_name": name})
    assert response.status_code == 200, response.text
    return response.json()["workspace"]["workspace_id"]


def _add_member(user: TestClient, workspace_id: str, role: str) -> None:
    # No invite endpoint yet: memberships other than the creator's go in directly.
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO members (user_id, workspace_id, member_role) "
                "VALUES (:u, :w, CAST(:r AS member_role_enum))"
            ),
            {"u": _user_id(user), "w": workspace_id, "r": role},
        )


# --- creating and listing workspaces ------------------------------------------


def test_creator_becomes_the_owner(alice: TestClient):
    workspace_id = _workspace(alice, "alice-ws")
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT user_id::text, member_role::text FROM members WHERE workspace_id = :w"),
            {"w": workspace_id},
        ).all()
    assert rows == [(_user_id(alice), "owner")]


def test_list_shows_only_my_workspaces(alice: TestClient, bob: TestClient):
    mine = _workspace(alice, "alice-ws")
    shared = _workspace(bob, "shared-ws")
    _workspace(bob, "bob-only-ws")
    _add_member(alice, shared, "viewer")

    listed = {w["workspace_id"] for w in alice.get("/workspaces/").json()["workspaces"]}
    assert listed == {mine, shared}


def test_creating_a_workspace_needs_a_token(client: TestClient):
    assert client.post("/workspaces", json={"workspace_name": "x"}).status_code == 401
    assert client.get("/workspaces/").status_code == 401


# --- reading a workspace -------------------------------------------------------


@pytest.mark.parametrize("role", ["viewer", "editor", "owner"])
def test_every_member_can_read_the_workspace(alice: TestClient, bob: TestClient, role: str):
    workspace_id = _workspace(alice, "alice-ws")
    _add_member(bob, workspace_id, role)

    response = bob.get(f"/workspaces/{workspace_id}")
    assert response.status_code == 200
    assert response.json()["workspace"]["workspace_id"] == workspace_id


def test_outsider_gets_the_same_404_as_an_unknown_id(alice: TestClient, bob: TestClient):
    workspace_id = _workspace(alice, "alice-ws")

    not_yours = bob.get(f"/workspaces/{workspace_id}")
    does_not_exist = bob.get(f"/workspaces/{uuid.uuid4()}")
    assert not_yours.status_code == does_not_exist.status_code == 404
    assert not_yours.json() == does_not_exist.json()


def test_membership_in_one_workspace_does_not_open_another(alice: TestClient, bob: TestClient):
    mine = _workspace(alice, "alice-ws")
    theirs = _workspace(bob, "bob-ws")

    assert alice.get(f"/workspaces/{mine}").status_code == 200
    assert alice.get(f"/workspaces/{theirs}").status_code == 404


def test_no_token_is_401_before_membership_is_checked(alice: TestClient, client: TestClient):
    workspace_id = _workspace(alice, "alice-ws")
    assert client.get(f"/workspaces/{workspace_id}").status_code == 401


# --- every workspace route, by role --------------------------------------------
# Bob is given each role in Alice's workspace (or none) and tries every route.
# Expected: below the route's minimum role -> 403; not a member -> 404.

ROUTES = {
    # name: (method, path, json body, minimum role)
    "read workspace": ("get", "", None, "viewer"),
    "list documents": ("get", "/documents/", None, "viewer"),
    "read document": ("get", "/documents/{doc}", None, "viewer"),
    "add document": ("post", "/documents/", {"document_name": "new"}, "editor"),
    "rename document": ("patch", "/documents/{doc}", {"document_name": "renamed"}, "editor"),
    "balance": ("get", "/balance", None, "viewer"),
    "debit": ("post", "/debits", {"amount": 1}, "editor"),
    "grant credits": ("post", "/credits", {"amount": 1}, "owner"),
}
RANK = {"viewer": 1, "editor": 2, "owner": 3}


@pytest.mark.parametrize("role", [None, "viewer", "editor", "owner"], ids=lambda r: r or "outsider")
@pytest.mark.parametrize("route", ROUTES)
def test_route_access_by_role(alice: TestClient, bob: TestClient, route: str, role: str | None):
    method, path, body, minimum = ROUTES[route]
    workspace_id = _workspace(alice, "alice-ws")
    doc = alice.post(f"/workspaces/{workspace_id}/documents/", json={"document_name": "d"})
    alice.post(f"/workspaces/{workspace_id}/credits", json={"amount": 10})
    if role is not None:
        _add_member(bob, workspace_id, role)

    url = f"/workspaces/{workspace_id}" + path.format(doc=doc.json()["document"]["document_id"])
    kwargs = {} if body is None else {"json": body}
    response = getattr(bob, method)(url, headers={"Idempotency-Key": str(uuid.uuid4())}, **kwargs)

    if role is None:
        expected = 404
    elif RANK[role] < RANK[minimum]:
        expected = 403
    else:
        expected = 202 if route == "add document" else 200
    assert response.status_code == expected, response.text


# --- the role ranking, checked on the dependency itself ------------------------


class _StubMembers:
    def __init__(self, role: MembersRoleEnum | None) -> None:
        self.role = role

    def get_role(self, user_id, workspace_id):
        return self.role


_USER = UserRecord(
    user_id=str(uuid.uuid4()),
    email="alice@example.com",
    hashed_password="$argon2id$unused",
    created_at="2026-12-12T00:00:00Z",
    updated_at="2026-12-12T00:00:00Z",
)
V, E, O = MembersRoleEnum.viewer, MembersRoleEnum.editor, MembersRoleEnum.owner


@pytest.mark.parametrize(
    ("role", "minimum", "allowed"),
    [
        (V, V, True), (E, V, True), (O, V, True),
        (V, E, False), (E, E, True), (O, E, True),
        (V, O, False), (E, O, False), (O, O, True),
    ],
)  # fmt: skip
def test_role_must_be_at_least_the_minimum(role, minimum, allowed):
    check = require_role(minimum)
    workspace_id = uuid.uuid4()
    if allowed:
        membership = check(workspace_id, _USER, _StubMembers(role))
        assert membership.role == role and membership.workspace_id == workspace_id
    else:
        with pytest.raises(HTTPException) as exc:
            check(workspace_id, _USER, _StubMembers(role))
        assert exc.value.status_code == 403


def test_no_membership_row_is_404_whatever_the_minimum():
    for minimum in (V, E, O):
        with pytest.raises(HTTPException) as exc:
            require_role(minimum)(uuid.uuid4(), _USER, _StubMembers(None))
        assert exc.value.status_code == 404
