"""Login rate limit: failed logins counted per email and per IP in Redis.

conftest flushes Redis db 15 before each test, so every test starts at zero.
TestClient's `client=(ip, port)` sets request.client.host, so a test can send
from several IPs.
"""

import pytest
from fastapi.testclient import TestClient

from corpusly.cache.keys import get_rate_limit_email_key, get_rate_limit_ip_key
from corpusly.main import app
from corpusly.redis_client import redis_client
from corpusly.security.rate_limit import EMAIL_TRY_LIMIT, IP_TRY_LIMIT, WINDOW_SECONDS

EMAIL = "alice@example.com"
PASSWORD = "correct horse battery staple"


def _from_ip(ip: str) -> TestClient:
    return TestClient(app, client=(ip, 50000))


def _login(client: TestClient, email: str = EMAIL, password: str = "wrong password"):
    return client.post("/auth/login", json={"email": email, "password": password})


@pytest.fixture
def alice_account(client: TestClient) -> None:
    response = client.post("/auth/signup", json={"email": EMAIL, "password": PASSWORD})
    assert response.status_code == 200


def test_email_limit_blocks_even_the_right_password(alice_account, client: TestClient):
    statuses = [_login(client).status_code for _ in range(EMAIL_TRY_LIMIT)]
    assert statuses == [401] * EMAIL_TRY_LIMIT

    blocked = _login(client)
    assert blocked.status_code == 429
    assert 0 < int(blocked.headers["Retry-After"]) <= WINDOW_SECONDS
    # Blocked means blocked: otherwise guess 11 would still be checked.
    assert _login(client, password=PASSWORD).status_code == 429


def test_unknown_email_gets_exactly_the_same_responses(alice_account):
    # A 429 only for emails that have accounts would reveal which ones do.
    # Separate IPs, so the two runs don't share the IP counter.
    real = [_login(_from_ip("10.0.0.1")).status_code for _ in range(EMAIL_TRY_LIMIT + 1)]
    unknown = [
        _login(_from_ip("10.0.0.2"), email="nobody@example.com").status_code
        for _ in range(EMAIL_TRY_LIMIT + 1)
    ]
    assert real == unknown == [401] * EMAIL_TRY_LIMIT + [429]


def test_email_limit_holds_across_ips(alice_account):
    # One guess from each of many IPs: the IP counters stay at 1, the email's doesn't.
    for i in range(EMAIL_TRY_LIMIT):
        assert _login(_from_ip(f"10.0.1.{i}")).status_code == 401
    assert _login(_from_ip("10.0.1.200")).status_code == 429


def test_ip_limit_blocks_spraying_across_emails():
    # One password tried against many emails: every email counter stays at 1.
    sprayer = _from_ip("10.0.2.1")
    for i in range(IP_TRY_LIMIT):
        assert _login(sprayer, email=f"user{i}@example.com", password="Winter2026!").status_code == 401
    assert _login(sprayer, email="fresh@example.com").status_code == 429
    # Only that IP: another one is still served.
    assert _login(_from_ip("10.0.2.2"), email="fresh@example.com").status_code == 401


def test_email_variants_share_one_counter(alice_account, client: TestClient):
    # Normalised before keying, like the users table: case and spaces don't give an
    # attacker extra attempts.
    variants = ["ALICE@example.com", " alice@EXAMPLE.com ", "Alice@Example.Com"]
    for i in range(EMAIL_TRY_LIMIT):
        assert _login(client, email=variants[i % len(variants)]).status_code == 401
    assert _login(client, email=EMAIL).status_code == 429


def test_success_resets_the_email_counter_but_not_the_ip_counter(
    alice_account, client: TestClient
):
    for _ in range(EMAIL_TRY_LIMIT - 1):
        assert _login(client).status_code == 401
    assert _login(client, password=PASSWORD).status_code == 200

    assert redis_client.get(get_rate_limit_email_key(EMAIL)) is None
    # Not reset: an attacker with an account of their own could otherwise log in
    # every few guesses and the IP limit would never trip.
    assert redis_client.get(get_rate_limit_ip_key("testclient")) == str(EMAIL_TRY_LIMIT - 1)
    for _ in range(EMAIL_TRY_LIMIT - 1):
        assert _login(client).status_code == 401


def test_window_starts_at_the_first_failure(alice_account, client: TestClient):
    # Fixed window (EXPIRE NX): later failures don't push the expiry back.
    assert _login(client).status_code == 401
    key = get_rate_limit_email_key(EMAIL)
    assert 0 < redis_client.ttl(key) <= WINDOW_SECONDS
    redis_client.expire(key, 100)  # as if the first failure was 800 s ago

    assert _login(client).status_code == 401
    assert redis_client.ttl(key) <= 100


def test_blocked_login_does_not_run_argon2(
    alice_account, client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    # The check is before the user lookup and Argon2: a blocked attempt costs one
    # Redis round trip, not ~40 ms of CPU (measured: 2.5 ms vs 39.9 ms).
    from corpusly.routes import auth as auth_routes

    for _ in range(EMAIL_TRY_LIMIT):
        _login(client)

    calls = []
    real_verify = auth_routes.verify_password

    def counting_verify(stored_hash: str, provided_password: str) -> bool:
        calls.append(stored_hash)
        return real_verify(stored_hash, provided_password)

    monkeypatch.setattr(auth_routes, "verify_password", counting_verify)
    assert _login(client).status_code == 429
    assert calls == []


def test_retry_after_is_the_longest_wait_among_blocking_keys(client: TestClient):
    email_key = get_rate_limit_email_key(EMAIL)
    ip_key = get_rate_limit_ip_key("testclient")

    # Only the email is blocked: the IP key's longer TTL doesn't count, the caller
    # can retry when the email key expires.
    redis_client.set(email_key, EMAIL_TRY_LIMIT, ex=100)
    redis_client.set(ip_key, 1, ex=800)
    assert int(_login(client).headers["Retry-After"]) <= 100

    # Both blocked: the caller must wait for both, so the longer one.
    redis_client.set(ip_key, IP_TRY_LIMIT, ex=700)
    assert int(_login(client).headers["Retry-After"]) > 600
