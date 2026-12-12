import logging

import pytest

from corpusly.security.passwords import hash_password, verify_password

PASSWORD = "correct horse battery staple"


def test_hash_is_argon2id_and_does_not_contain_the_password():
    hashed = hash_password(PASSWORD)
    assert hashed.startswith("$argon2id$")
    assert PASSWORD not in hashed


def test_right_password_verifies():
    assert verify_password(hash_password(PASSWORD), PASSWORD) is True


@pytest.mark.parametrize(
    "attempt",
    [
        "correct horse battery stapl",  # one character short
        "Correct horse battery staple",  # case matters
        "",
    ],
)
def test_wrong_password_returns_false(attempt: str):
    assert verify_password(hash_password(PASSWORD), attempt) is False


def test_same_password_hashed_twice_gives_different_hashes():
    # A fresh random salt per hash: two users with the same password don't
    # share a hash, and a precomputed table can't cover every salt.
    first, second = hash_password(PASSWORD), hash_password(PASSWORD)
    assert first != second
    assert verify_password(first, PASSWORD) and verify_password(second, PASSWORD)


@pytest.mark.parametrize(
    "corrupt",
    [
        "not-a-hash",
        "",
        "$2b$12$abcdefghijklmnopqrstuuSomeBcryptLookingHash",  # another algorithm
    ],
)
def test_corrupt_hash_returns_false_and_logs(corrupt: str, caplog: pytest.LogCaptureFixture):
    with caplog.at_level(logging.ERROR, logger="corpusly.security.passwords"):
        assert verify_password(corrupt, PASSWORD) is False
    assert "not a valid argon2 hash" in caplog.text
    # The log line must never carry the password or the stored hash.
    assert PASSWORD not in caplog.text
    if corrupt:
        assert corrupt not in caplog.text
