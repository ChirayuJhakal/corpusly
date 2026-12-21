"""Slow work inside a request: N concurrent uploads vs everyone else's requests.

    uv run uvicorn corpusly.main:app --port 8001          # in another terminal
    uv run python scripts/load_sync_ingest.py --uploads 5
    uv run python scripts/load_sync_ingest.py --uploads 15

Each upload is a document of --chunks chunks; ingestion sleeps
EMBED_SECONDS_PER_CHUNK per chunk inside the request (50 x 0.2 s = 10 s), holding
a worker thread and the DB connection its INSERT took.

While the uploads run, a new GET /auth/me starts every --probe-ms ms, each on its
own thread, whether or not earlier ones have answered: each probe is a user arriving
at that moment. It does one 0.3 ms query, so extra latency is waiting: for a thread
(40 in FastAPI's pool) or a DB connection (pool_size 4 + max_overflow 6 = 10,
pool_timeout 30 s).

Setup (removed at the end): a user load-<hex>@example.com and a workspace it owns.
"""

import argparse
import statistics
import threading
import time
import uuid

import httpx
from sqlalchemy import text

from corpusly.database import engine
from corpusly.ingestion import CHUNK_SIZE, EMBED_SECONDS_PER_CHUNK

PASSWORD = "correct horse battery staple"


def pct(values: list[float], q: int) -> float:
    return statistics.quantiles(values, n=100)[q - 1] if len(values) > 1 else values[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://localhost:8001")
    parser.add_argument("--uploads", type=int, default=5)
    parser.add_argument("--chunks", type=int, default=50)
    parser.add_argument("--probe-ms", type=int, default=100)
    parser.add_argument("--baseline-seconds", type=float, default=3.0)
    args = parser.parse_args()
    engine.echo = False

    tag = uuid.uuid4().hex[:8]
    email = f"load-{tag}@example.com"
    workspace_id = None
    # No client timeout: we want to see how long the server makes us wait.
    client = httpx.Client(base_url=args.base_url, timeout=None)
    try:
        client.post("/auth/signup", json={"email": email, "password": PASSWORD})
        token = client.post("/auth/login", json={"email": email, "password": PASSWORD}).json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        created = client.post("/workspaces/", json={"workspace_name": f"load-{tag}"}, headers=headers)
        workspace_id = created.json()["workspace"]["workspace_id"]
        content = "x" * (CHUNK_SIZE * args.chunks)

        probes: list[tuple[float, float, int]] = []  # (start offset s, latency ms, status)
        stop = threading.Event()
        t0 = time.perf_counter()

        probe_threads: list[threading.Thread] = []

        def one_probe() -> None:
            started = time.perf_counter()
            with httpx.Client(base_url=args.base_url, timeout=None, headers=headers) as c:
                status = c.get("/auth/me").status_code
            probes.append((started - t0, (time.perf_counter() - started) * 1000, status))

        def probe() -> None:
            while not stop.is_set():
                t = threading.Thread(target=one_probe)
                t.start()
                probe_threads.append(t)
                time.sleep(args.probe_ms / 1000)

        uploads: list[tuple[float, int]] = []  # (seconds, status)

        def upload(i: int) -> None:
            with httpx.Client(base_url=args.base_url, timeout=None, headers=headers) as c:
                started = time.perf_counter()
                r = c.post(
                    f"/workspaces/{workspace_id}/documents/",
                    json={"document_name": f"doc-{i}", "content": content},
                )
                uploads.append((time.perf_counter() - started, r.status_code))

        prober = threading.Thread(target=probe)
        prober.start()
        time.sleep(args.baseline_seconds)  # probes with nothing else running
        upload_start = time.perf_counter() - t0
        workers = [threading.Thread(target=upload, args=(i,)) for i in range(args.uploads)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
        upload_end = time.perf_counter() - t0
        # With a queue the uploads return at once (202) and the work happens later in
        # the worker: keep probing until every document has left pending/processing.
        ingest_done_at = None
        if any(code == 202 for _, code in uploads):
            while True:
                listing = client.get(
                    f"/workspaces/{workspace_id}/documents/?limit=100", headers=headers
                ).json()["documents"]
                statuses = {d["status"] for d in listing}
                if not statuses & {"pending", "processing"}:
                    ingest_done_at = time.perf_counter() - t0
                    final = sorted(statuses)
                    break
                time.sleep(0.5)
            upload_end = ingest_done_at
        time.sleep(1)
        stop.set()
        prober.join()
        for t in probe_threads:
            t.join()

        ingest_s = args.chunks * EMBED_SECONDS_PER_CHUNK
        print(f"{args.uploads} concurrent uploads of {args.chunks} chunks "
              f"(ingest {ingest_s:.0f} s each), all done after {upload_end - upload_start:.1f} s")
        times = sorted(s for s, _ in uploads)
        codes = sorted({c for _, c in uploads})
        print(f"  upload time: min {times[0]:.1f} s, median {statistics.median(times):.1f} s, "
              f"max {times[-1]:.1f} s; statuses {codes}")
        if ingest_done_at is not None:
            print(f"  all documents ingested after {ingest_done_at - upload_start:.1f} s, "
                  f"final statuses {final}")

        baseline = [ms for at, ms, _ in probes if at < upload_start]
        during = [(ms, st) for at, ms, st in probes if upload_start <= at < upload_end]
        lat = [ms for ms, _ in during]
        errors = sorted({st for _, st in during if st != 200})
        n_err = sum(1 for _, st in during if st != 200)
        slow = sum(1 for ms in lat if ms > 1000)
        print(f"  GET /auth/me before uploads: p50 {statistics.median(baseline):.1f} ms ({len(baseline)} probes)")
        print(f"  GET /auth/me during uploads + ingestion ({len(during)} probes): p50 {statistics.median(lat):.0f} ms, "
              f"p95 {pct(lat, 95):.0f} ms, max {max(lat):.0f} ms; over 1 s: {slow}; "
              f"errors: {n_err} {errors or ''}")
    finally:
        client.close()
        if workspace_id is not None:
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM workspaces WHERE workspace_id = :w"), {"w": workspace_id})
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE email = :e"), {"e": email})


if __name__ == "__main__":
    main()
