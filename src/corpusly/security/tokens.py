import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

from corpusly.config import settings
from corpusly.errors import InvalidToken

# The server decides the algorithm, never the token: a header claiming anything
ALGORITHM = "HS256"


def _b64url_encode(data: bytes) -> str:
    # base64url without the trailing "=" padding, as JWT requires.
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    # Put the stripped padding back; urlsafe_b64decode refuses input whose length
    # isn't a multiple of 4. Returns bytes: a signature isn't valid UTF-8.
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(signing_input: str) -> str:
    # One function for both sides, so create and decode can't drift apart:
    # the decoder must rebuild the signature byte for byte the way it was made.
    digest = hmac.new(
        settings.jwt_secret.encode("utf-8"),
        signing_input.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return _b64url_encode(digest)


def _encode_json(obj: dict) -> str:
    return _b64url_encode(json.dumps(obj, separators=(",", ":")).encode("utf-8"))


def create_access_token(user_id: UUID, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    header = {"alg": ALGORITHM, "typ": "JWT"}
    payload = {
        "sub": str(user_id),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.access_token_ttl_minutes)).timestamp()),
    }
    signing_input = f"{_encode_json(header)}.{_encode_json(payload)}"
    return f"{signing_input}.{_sign(signing_input)}"


def decode_access_token(token: str, now: datetime | None = None) -> dict:
    """Return the payload of a valid token, or raise InvalidToken.

    Order matters: algorithm, then signature, and only then is anything in the
    payload (including exp) trusted.
    """
    parts = token.split(".")
    if len(parts) != 3:
        raise InvalidToken("token must have 3 parts")
    header_b64, payload_b64, signature_b64 = parts

    # Only decoding errors become InvalidToken. binascii.Error, UnicodeDecodeError
    # and JSONDecodeError are all ValueErrors. A real bug (say, a TypeError) still
    # crashes instead of hiding as "invalid token".
    try:
        header = json.loads(_b64url_decode(header_b64))
    except ValueError as exc:
        raise InvalidToken("header is not base64url JSON") from exc
    if not isinstance(header, dict) or header.get("alg") != ALGORITHM:
        raise InvalidToken("unexpected algorithm")

    # compare_digest takes the same time wherever the first difference is, so
    # timing can't be used to guess the signature one byte at a time.
    expected = _sign(f"{header_b64}.{payload_b64}")
    if not hmac.compare_digest(expected.encode("ascii"), signature_b64.encode("utf-8")):
        raise InvalidToken("bad signature")

    try:
        payload = json.loads(_b64url_decode(payload_b64))
    except ValueError as exc:
        raise InvalidToken("payload is not base64url JSON") from exc
    if not isinstance(payload, dict):
        raise InvalidToken("payload is not an object")

    exp = payload.get("exp")
    if not isinstance(exp, int) or isinstance(exp, bool):
        raise InvalidToken("missing or non-integer exp")
    now = now or datetime.now(UTC)
    if exp <= int(now.timestamp()):
        raise InvalidToken("token expired")
    return payload
