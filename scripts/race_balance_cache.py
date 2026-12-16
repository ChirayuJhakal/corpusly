"""Reproduce the cache-aside race on GET /balance, with delete-after-commit in place.

    uv run python scripts/race_balance_cache.py               # forced race, real TTL
    uv run python scripts/race_balance_cache.py --ttl 5       # same, shorter wait
    uv run python scripts/race_balance_cache.py --no-ttl      # what the TTL protects against
    uv run python scripts/race_balance_cache.py --rounds 500  # + how often it happens unforced
    uv run python scripts/race_balance_cache.py --rounds 500 --gap-ms 2

The race. A balance read that misses does two separate things:
    1. SUM the ledger in Postgres
    2. SET the result in Redis
A debit that commits and deletes the key between 1 and 2 deletes nothing (the key
isn't there yet); then 2 stores the pre-debit balance. Nothing deletes it again: it
stays wrong until the TTL expires.

Part 1 forces the timing: the reader's SET is paused until the debit has committed
(and run its delete), then released. Part 2 starts a reader and a debit at the same
moment with no pause, many times, and counts how often the cache is left stale.
--gap-ms adds a sleep between the SUM and the SET in part 2: in-process the gap is
microseconds; across a network (or under load, or a GC pause) it's longer.

Runs the app in-process (TestClient) against the dev DB and dev Redis from .env.
Setup (removed at the end): a user race-<hex>@example.com, an owned workspace,
credits granted through the API.
"""

import argparse
import threading
import time
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import text

import corpusly.cache.balance as balance_cache
from corpusly.cache.keys import balance_key
from corpusly.database import engine
from corpusly.main import app
from corpusly.redis_client import redis_client

PASSWORD = "correct horse battery staple"


def db_balance(workspace_id: str) -> int:
    with engine.connect() as conn:
        return int(conn.execute(
            text("SELECT COALESCE(SUM(amount), 0) FROM ledger_entries WHERE workspace_id = :w"),
            {"w": workspace_id},
        ).scalar_one())


def debit(client: TestClient, workspace_id: str, amount: int) -> None:
    response = client.post(
        f"/workspaces/{workspace_id}/debits",
        json={"amount": amount},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert response.status_code == 200, response.text


def api_balance(client: TestClient, workspace_id: str) -> int:
    response = client.get(f"/workspaces/{workspace_id}/balance")
    assert response.status_code == 200, response.text
    return response.json()["workspace_credit_balance"]


def forced_race(client: TestClient, headers: dict, workspace_id: str, args) -> None:
    key = balance_key(uuid.UUID(workspace_id))
    redis_client.delete(key)
    before = db_balance(workspace_id)

    # Pause the reader between its SUM and its SET: an instance attribute shadows
    # Redis.set, so only this client's balance SETs wait.
    real_set = redis_client.set
    reached_set, release_set = threading.Event(), threading.Event()

    def paused_set(name, value, *a, **kw):
        if name == key:
            reached_set.set()
            release_set.wait(10)
        return real_set(name, value, *a, **kw)

    redis_client.set = paused_set
    reader_saw: list[int] = []
    reader = threading.Thread(
        target=lambda: reader_saw.append(api_balance(TestClient(app, headers=headers), workspace_id))
    )
    try:
        reader.start()
        assert reached_set.wait(10), "reader never reached its SET"
        print(f"  reader: SUM = {before}, paused before SET")
        debit(client, workspace_id, args.debit)  # commits, then deletes the (absent) key
        print(f"  debit {args.debit}: committed; delete ran; key exists now: {bool(redis_client.exists(key))}")
        release_set.set()
        reader.join()
    finally:
        redis_client.set = real_set
    print(f"  reader: SET {reader_saw[0]}")

    real = db_balance(workspace_id)
    print(f"  GET /balance = {api_balance(client, workspace_id)}, Postgres SUM = {real}, "
          f"Redis TTL = {redis_client.ttl(key)} s")

    # Watch how long the wrong value is served.
    start = time.perf_counter()
    limit = args.watch if args.no_ttl else balance_cache.BALANCE_TTL_SECONDS + 5
    while time.perf_counter() - start < limit:
        if api_balance(client, workspace_id) == real:
            print(f"  stale for {time.perf_counter() - start:.1f} s, then correct "
                  f"(key expired, the next read recomputed)")
            return
        time.sleep(0.2)
    print(f"  still stale after {limit} s: GET /balance = {api_balance(client, workspace_id)}, "
          f"real = {real}, TTL = {redis_client.ttl(key)} (-1 = never expires)")
    redis_client.delete(key)


def unforced_rounds(client: TestClient, headers: dict, workspace_id: str, args) -> None:
    key = balance_key(uuid.UUID(workspace_id))
    reader_client = TestClient(app, headers=headers)
    debit_client = TestClient(app, headers=headers)
    real_set = redis_client.set

    def delayed_set(name, value, *a, **kw):
        if name == key:
            time.sleep(args.gap_ms / 1000)
        return real_set(name, value, *a, **kw)

    if args.gap_ms:
        redis_client.set = delayed_set
    stale = 0
    try:
        stale = _run_rounds(reader_client, debit_client, workspace_id, key, args.rounds)
    finally:
        redis_client.set = real_set
    redis_client.delete(key)
    print(f"  {stale} of {args.rounds} rounds left a stale balance in the cache "
          f"({stale / args.rounds:.1%}), gap {args.gap_ms} ms")


def _run_rounds(reader_client, debit_client, workspace_id: str, key: str, rounds: int) -> int:
    stale = 0
    for _ in range(rounds):
        redis_client.delete(key)
        barrier = threading.Barrier(2)

        def read(barrier=barrier):
            barrier.wait()
            api_balance(reader_client, workspace_id)

        def write(barrier=barrier):
            barrier.wait()
            debit(debit_client, workspace_id, 1)

        threads = [threading.Thread(target=read), threading.Thread(target=write)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        cached = redis_client.get(key)
        if cached is not None and int(cached) != db_balance(workspace_id):
            stale += 1
    return stale


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ttl", type=int, default=None,
                        help=f"override BALANCE_TTL_SECONDS (default {balance_cache.BALANCE_TTL_SECONDS})")
    parser.add_argument("--no-ttl", action="store_true", help="cache without expiry")
    parser.add_argument("--watch", type=int, default=20, help="seconds to watch with --no-ttl")
    parser.add_argument("--debit", type=int, default=30)
    parser.add_argument("--rounds", type=int, default=0, help="unforced rounds (0 = skip)")
    parser.add_argument("--gap-ms", type=float, default=0.0,
                        help="part 2: sleep between the reader's SUM and its SET")
    args = parser.parse_args()

    engine.echo = False
    if args.ttl is not None:
        balance_cache.BALANCE_TTL_SECONDS = args.ttl  # read at call time by CachedBalance.get
    if args.no_ttl:
        balance_cache.BALANCE_TTL_SECONDS = None  # SET with ex=None: no expiry

    tag = uuid.uuid4().hex[:8]
    email = f"race-{tag}@example.com"
    workspace_id = None
    with TestClient(app) as client:
        try:
            client.post("/auth/signup", json={"email": email, "password": PASSWORD})
            login = client.post("/auth/login", json={"email": email, "password": PASSWORD})
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            client.headers.update(headers)
            created = client.post("/workspaces/", json={"workspace_name": f"race-{tag}"})
            workspace_id = created.json()["workspace"]["workspace_id"]
            grant = client.post(f"/workspaces/{workspace_id}/credits",
                                json={"amount": 100 + args.rounds})
            assert grant.status_code == 200, grant.text

            ttl = "none" if args.no_ttl else f"{balance_cache.BALANCE_TTL_SECONDS} s"
            print(f"Part 1: forced race (TTL {ttl})")
            forced_race(client, headers, workspace_id, args)
            if args.rounds:
                print(f"Part 2: {args.rounds} unforced rounds, reader and debit started together")
                unforced_rounds(client, headers, workspace_id, args)
        finally:
            if workspace_id is not None:
                redis_client.delete(balance_key(uuid.UUID(workspace_id)))
                with engine.begin() as conn:
                    conn.execute(text("DELETE FROM ledger_entries WHERE workspace_id = :w"),
                                 {"w": workspace_id})
                    conn.execute(text("DELETE FROM workspaces WHERE workspace_id = :w"),
                                 {"w": workspace_id})
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM users WHERE email = :e"), {"e": email})


if __name__ == "__main__":
    main()
