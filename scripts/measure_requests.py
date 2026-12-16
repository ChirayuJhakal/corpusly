"""Measure authenticated routes: SQL statements per request, where the DB time goes,
and latency percentiles. Decides what (if anything) is worth caching.

    uv run python scripts/measure_requests.py                      # local Postgres
    uv run python scripts/measure_requests.py --latency-ms 1       # + 1 ms per statement
    uv run python scripts/measure_requests.py --ledger-entries 100000

Runs the app in-process through TestClient against the database in settings (the
dev DB `corpusly` via .env), like scripts/measure_list.py. Requests are sent one at
a time, so every statement recorded between send and response belongs to that
request.

Setup (removed at the end unless --keep): a user measure-<hex>@example.com, a
workspace it owns, --documents documents, and --ledger-entries grants of 1 credit
inserted directly with generate_series (a long-lived workspace's ledger).

Each statement is timed from before_cursor_execute to after_cursor_execute (the
driver's execute, so it includes the round trip to Postgres) and classified:
  user   - get_current_user's lookup (FROM users WHERE users.user_id = ...)
  member - require_role's lookup (SELECT members.member_role ...)
  route  - everything the route itself runs
BEGIN/COMMIT are not cursor executes, so they're in the total but not in "SQL ms".

--latency-ms sleeps inside every statement's timing window: a local Postgres answers
in microseconds, a real one is across a network. A Redis cache has a round trip
too, so caching a query saves (query time - Redis time), not the whole query.

GET /balance is served from Redis (cache/balance.py): after the first request every
request is a hit, so its "route" SQL is 0 and the Redis round trip is in p50 only.
"""

import argparse
import statistics
import time
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import event, text

from corpusly.database import engine
from corpusly.main import app
from corpusly.redis_client import redis_client

PASSWORD = "correct horse battery staple"


def classify(statement: str) -> str:
    flat = " ".join(statement.split())
    if flat.startswith("SELECT members.member_role FROM members"):
        return "member"
    if "FROM users WHERE users.user_id" in flat:
        return "user"
    return "route"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--requests", type=int, default=300)
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--latency-ms", type=float, default=0.0)
    parser.add_argument("--documents", type=int, default=20)
    parser.add_argument("--ledger-entries", type=int, default=10_000)
    parser.add_argument("--keep", action="store_true", help="leave the setup rows in the DB")
    args = parser.parse_args()

    engine.echo = False  # echo itself costs time and would skew the numbers
    delay = args.latency_ms / 1000
    recorded: list[tuple[str, float]] = []  # (kind, ms) for the request in flight

    @event.listens_for(engine, "before_cursor_execute")
    def before(conn, cursor, statement, parameters, context, executemany):
        if delay:
            time.sleep(delay)
        conn.info.setdefault("t0", []).append(time.perf_counter() - (delay or 0))

    @event.listens_for(engine, "after_cursor_execute")
    def after(conn, cursor, statement, parameters, context, executemany):
        started = conn.info["t0"].pop()
        recorded.append((classify(statement), (time.perf_counter() - started) * 1000))

    tag = uuid.uuid4().hex[:8]
    email = f"measure-{tag}@example.com"
    workspace_id = None
    with TestClient(app) as client:
        try:
            # --- setup -------------------------------------------------------
            client.post("/auth/signup", json={"email": email, "password": PASSWORD})
            login = client.post("/auth/login", json={"email": email, "password": PASSWORD})
            client.headers["Authorization"] = f"Bearer {login.json()['access_token']}"
            created = client.post("/workspaces/", json={"workspace_name": f"measure-{tag}"})
            workspace_id = created.json()["workspace"]["workspace_id"]
            doc_id = None
            for i in range(args.documents):
                doc = client.post(
                    f"/workspaces/{workspace_id}/documents/", json={"document_name": f"doc-{i}"}
                )
                doc_id = doc.json()["document"]["document_id"]
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO ledger_entries (workspace_id, amount, entry_type) "
                        "SELECT :w, 1, 'grant'::entry_type_enum FROM generate_series(1, :n)"
                    ),
                    {"w": workspace_id, "n": args.ledger_entries},
                )
                conn.execute(text("ANALYZE ledger_entries"))

            routes = {
                "GET /auth/me": "/auth/me",
                "GET /workspaces/": "/workspaces/?limit=50",
                "GET /workspaces/{id}": f"/workspaces/{workspace_id}",
                "GET .../documents/": f"/workspaces/{workspace_id}/documents/",
                "GET .../documents/{id}": f"/workspaces/{workspace_id}/documents/{doc_id}",
                "GET .../balance": f"/workspaces/{workspace_id}/balance",
            }

            print(
                f"requests={args.requests} per route, latency={args.latency_ms} ms/statement, "
                f"documents={args.documents}, ledger entries={args.ledger_entries:,}"
            )
            print(
                f"{'route':24} {'SQL/req':>7} {'p50':>7} {'p95':>7} │ {'user':>6} {'member':>6} "
                f"{'route':>6} {'SQL ms':>6} │ {'auth % of p50':>13}"
            )
            # --- measure -----------------------------------------------------
            for name, path in routes.items():
                totals: list[float] = []
                per_kind: dict[str, list[float]] = {"user": [], "member": [], "route": []}
                counts: set[int] = set()
                for i in range(args.warmup + args.requests):
                    recorded.clear()
                    start = time.perf_counter()
                    response = client.get(path)
                    elapsed = (time.perf_counter() - start) * 1000
                    if response.status_code != 200:
                        raise SystemExit(f"{path} -> {response.status_code}: {response.text[:200]}")
                    if i < args.warmup:  # first calls pay one-off costs (pool, plan caches)
                        continue
                    totals.append(elapsed)
                    counts.add(len(recorded))
                    for kind, values in per_kind.items():
                        values.append(sum(ms for k, ms in recorded if k == kind))

                cuts = statistics.quantiles(totals, n=100)
                med = {k: statistics.median(v) for k, v in per_kind.items()}
                sql = sum(med.values())
                auth_share = (med["user"] + med["member"]) / cuts[49] * 100
                print(
                    f"{name:24} {','.join(map(str, sorted(counts))):>7} "
                    f"{cuts[49]:6.2f}  {cuts[94]:6.2f}  │ {med['user']:6.2f} {med['member']:6.2f} "
                    f"{med['route']:6.2f} {sql:6.2f} │ {auth_share:12.0f}%"
                )
            print("all times in ms; user/member/route/SQL ms are medians per request")
        finally:
            if args.keep or workspace_id is None:
                print(f"left in the DB: user {email}, workspace measure-{tag}")
            else:
                # ledger_entries is ON DELETE RESTRICT: delete them first.
                # documents and members cascade with the workspace.
                with engine.begin() as conn:
                    conn.execute(text("DELETE FROM ledger_entries WHERE workspace_id = :w"),
                                 {"w": workspace_id})
                    conn.execute(text("DELETE FROM workspaces WHERE workspace_id = :w"),
                                 {"w": workspace_id})
                    conn.execute(text("DELETE FROM users WHERE email = :e"), {"e": email})
                redis_client.delete(f"balance:{workspace_id}")


if __name__ == "__main__":
    main()
