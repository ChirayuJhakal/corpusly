import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from corpusly.database import engine
from corpusly.security.tokens import create_access_token

PASSWORD = "correct horse battery staple"


def _signup(client: TestClient, email: str = "alice@example.com", password: str = PASSWORD):
    return client.post("/auth/signup", json={"email": email, "password": password})


def _login(client: TestClient, email: str = "alice@example.com", password: str = PASSWORD):
    return client.post("/auth/login", json={"email": email, "password": password})


def test_signup_returns_the_user_without_the_hash(client: TestClient):
    response = _signup(client)
    assert response.status_code == 200
    user = response.json()["user"]
    assert user["email"] == "alice@example.com"
    assert "hashed_password" not in user
    assert PASSWORD not in response.text


def test_signup_stores_an_argon2_hash_not_the_password(client: TestClient):
    _signup(client)
    with engine.connect() as conn:
        stored = conn.execute(text("SELECT hashed_password FROM users")).scalar_one()
    assert stored.startswith("$argon2id$")
    assert PASSWORD not in stored


def test_email_is_stored_lowercase(client: TestClient):
    response = _signup(client, email="Alice@Example.COM")
    assert response.status_code == 200
    assert response.json()["user"]["email"] == "alice@example.com"


def test_duplicate_email_is_409_whatever_the_case(client: TestClient):
    assert _signup(client, email="alice@example.com").status_code == 200
    response = _signup(client, email="ALICE@example.com")
    assert response.status_code == 409


@pytest.mark.parametrize(
    ("email", "password"),
    [
        ("not-an-email", PASSWORD),
        ("alice@example.com", "short"),  # under 8
        ("alice@example.com", "x" * 129),  # over 128
    ],
)
def test_invalid_signup_is_422(client: TestClient, email: str, password: str):
    assert _signup(client, email=email, password=password).status_code == 422


def test_login_with_the_right_password(client: TestClient):
    _signup(client)
    response = _login(client, email="Alice@Example.com")  # case doesn't matter
    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"].count(".") == 2


def test_wrong_password_and_unknown_email_look_the_same(client: TestClient):
    # Different answers would let anyone test which emails have accounts.
    _signup(client)
    wrong_password = _login(client, password="not the password")
    unknown_email = _login(client, email="nobody@example.com")

    assert wrong_password.status_code == unknown_email.status_code == 401
    assert wrong_password.json() == unknown_email.json()


def test_unknown_email_still_runs_argon2(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    # Timing leak guard. If login returned early for an unknown email, it would answer
    # in ~2 ms instead of ~40 ms, and the gap tells an attacker which emails have
    # accounts (measured: 2.4 ms vs 42.8 ms before the dummy hash, ~35 ms both after).
    # Asserting on time in a test is flaky, so assert the cause instead: Argon2 ran.
    # Patch the name the route module looks up: it imported verify_password directly.
    from corpusly.routes import auth as auth_routes

    calls = []
    real_verify = auth_routes.verify_password

    def counting_verify(stored_hash: str, provided_password: str) -> bool:
        calls.append(stored_hash)
        return real_verify(stored_hash, provided_password)

    monkeypatch.setattr(auth_routes, "verify_password", counting_verify)

    response = _login(client, email="nobody@example.com")
    assert response.status_code == 401
    assert calls == [auth_routes.DUMMY_HASH]


# --- GET /auth/me: the token proves who you are ---------------------------------


def _token(client: TestClient) -> str:
    _signup(client)
    return _login(client).json()["access_token"]


def _me(client: TestClient, token: str | None):
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    return client.get("/auth/me", headers=headers)


def test_me_returns_the_logged_in_user_without_the_hash(client: TestClient):
    response = _me(client, _token(client))
    assert response.status_code == 200
    assert response.json()["email"] == "alice@example.com"
    assert "hashed_password" not in response.json()
    assert "$argon2" not in response.text


def _forged_sub(sub) -> str:
    # A token we really signed, with a payload no login would produce.
    from corpusly.security import tokens

    signing_input = (
        f"{tokens._encode_json({'alg': 'HS256', 'typ': 'JWT'})}."
        f"{tokens._encode_json({'sub': sub, 'exp': 4102444800})}"
    )
    return f"{signing_input}.{tokens._sign(signing_input)}"


@pytest.mark.parametrize(
    "make_token",
    [
        pytest.param(lambda: None, id="no-header"),
        pytest.param(lambda: "abc", id="garbage"),
        pytest.param(
            lambda: create_access_token(uuid.uuid4(), now=datetime.now(UTC) - timedelta(days=1)),
            id="expired",
        ),
        pytest.param(lambda: create_access_token(uuid.uuid4()), id="user-does-not-exist"),
        pytest.param(lambda: _forged_sub("not-a-uuid"), id="sub-not-a-uuid"),
        pytest.param(lambda: _forged_sub(123), id="sub-not-a-string"),
    ],
)
def test_me_rejects_bad_tokens_with_401(client: TestClient, make_token):
    response = _me(client, make_token())
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_token_of_a_deleted_user_stops_working(client: TestClient):
    token = _token(client)
    assert _me(client, token).status_code == 200
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM users"))
    assert _me(client, token).status_code == 401
