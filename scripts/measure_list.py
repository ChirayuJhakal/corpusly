"""Measure one endpoint: SQL statements per request and latency percentiles.

    uv run python scripts/measure_list.py                         # GET /workspaces/?limit=100
    uv run python scripts/measure_list.py --latency-ms 1          # simulate 1 ms network round trip
    uv run python scripts/measure_list.py --path "/workspaces/?limit=10" --requests 500

Runs the app in-process through TestClient against the database in settings
(the dev DB `corpusly` via .env). Seed it first: uv run python scripts/seed.py

--latency-ms sleeps before every statement the engine sends. A local Postgres
answers in microseconds; a real one is across a network, and every query pays
the round trip. N+1 multiplies that cost by N, which is what this makes visible.
"""

import argparse
import statistics
import time

from fastapi.testclient import TestClient
from sqlalchemy import event

from corpusly.database import engine
from corpusly.main import app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--path", default="/workspaces/?limit=100")
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--warmup", type=int, default=10)
    parser.add_argument("--latency-ms", type=float, default=0.0)
    args = parser.parse_args()

    engine.echo = False  # echo itself costs time and would skew the numbers
    statements = 0
    delay = args.latency_ms / 1000

    # Fires once per SQL statement sent to Postgres, whatever triggered it:
    # an explicit query or a lazy load. That's what makes it an honest counter.
    @event.listens_for(engine, "before_cursor_execute")
    def count_statement(conn, cursor, statement, parameters, context, executemany):
        nonlocal statements
        statements += 1
        if delay:
            time.sleep(delay)

    timings_ms: list[float] = []
    counts: set[int] = set()
    with TestClient(app) as client:
        for i in range(args.warmup + args.requests):
            statements = 0
            start = time.perf_counter()
            response = client.get(args.path)
            elapsed = (time.perf_counter() - start) * 1000
            if response.status_code != 200:
                raise SystemExit(f"{args.path} -> {response.status_code}: {response.text[:200]}")
            if i >= args.warmup:  # the first calls pay one-off costs (pool, caches)
                timings_ms.append(elapsed)
                counts.add(statements)

    timings_ms.sort()
    cuts = statistics.quantiles(timings_ms, n=100)  # cuts[k-1] is the k-th percentile
    print(f"GET {args.path}   requests={args.requests}   simulated latency={args.latency_ms} ms/query")
    print(f"  SQL statements per request: {sorted(counts)}")
    print(
        f"  p50={cuts[49]:.1f} ms   p95={cuts[94]:.1f} ms   p99={cuts[98]:.1f} ms   "
        f"max={timings_ms[-1]:.1f} ms"
    )


if __name__ == "__main__":
    main()
