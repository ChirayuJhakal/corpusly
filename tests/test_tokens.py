import base64
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from corpusly.config import settings
from corpusly.errors import InvalidToken
from corpusly.security.tokens import create_access_token, decode_access_token

USER_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
OTHER_USER_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def _b64(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def _unb64(part: str) -> dict:
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def test_round_trip_returns_the_payload():
    token = create_access_token(USER_ID, now=NOW)
    payload = decode_access_token(token, now=NOW)
    assert payload["sub"] == str(USER_ID)
    assert payload["iat"] == int(NOW.timestamp())
    assert payload["exp"] - payload["iat"] == settings.access_token_ttl_minutes * 60


def test_token_is_a_three_part_jwt_with_hs256_header():
    header_b64, _, _ = create_access_token(USER_ID, now=NOW).split(".")
    assert _unb64(header_b64) == {"alg": "HS256", "typ": "JWT"}


def test_edited_payload_is_rejected():
    # Readable is not writable: swap sub for another user, keep the old signature.
    header_b64, payload_b64, signature_b64 = create_access_token(USER_ID, now=NOW).split(".")
    payload = _unb64(payload_b64)
    payload["sub"] = str(OTHER_USER_ID)
    forged = f"{header_b64}.{_b64(payload)}.{signature_b64}"
    with pytest.raises(InvalidToken, match="bad signature"):
        decode_access_token(forged, now=NOW)


def test_alg_none_is_rejected():
    # The classic forgery: claim the token is unsigned and send no signature.
    _, payload_b64, _ = create_access_token(USER_ID, now=NOW).split(".")
    forged = f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{payload_b64}."
    with pytest.raises(InvalidToken, match="unexpected algorithm"):
        decode_access_token(forged, now=NOW)


def test_signature_from_another_secret_is_rejected(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "jwt_secret", "some-other-secret")
    token = create_access_token(USER_ID, now=NOW)
    monkeypatch.undo()
    with pytest.raises(InvalidToken, match="bad signature"):
        decode_access_token(token, now=NOW)


def test_expired_token_is_rejected():
    token = create_access_token(USER_ID, now=NOW)
    ttl = timedelta(minutes=settings.access_token_ttl_minutes)
    decode_access_token(token, now=NOW + ttl - timedelta(seconds=1))  # still valid
    with pytest.raises(InvalidToken, match="expired"):
        decode_access_token(token, now=NOW + ttl)


@pytest.mark.parametrize(
    "garbage",
    ["", "abc", "a.b", "a.b.c.d", "!!!.###.$$$", "e30.e30.", "bm90IGpzb24.e30.sig"],
)
def test_garbage_is_rejected_not_a_crash(garbage: str):
    with pytest.raises(InvalidToken):
        decode_access_token(garbage, now=NOW)
