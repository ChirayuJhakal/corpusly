"""Fire concurrent debits at one workspace and check the balance invariant.

    uv run uvicorn corpusly.main:app                     # natural timing, in another terminal
    uv run python scripts/serve_widened.py --sleep-ms 200   # or: widened window
    uv run python scripts/race_debits.py                  # 10 runs x 50 debits of 10 against 100

Each run: create a fresh workspace (race-debit-<hex>), grant --grant credits,
release --concurrency threads at once (a Barrier), each sending one debit of
--amount, then read GET /balance.

Correct behaviour: exactly grant // amount debits succeed and the balance ends
at grant % amount, never below 0.

Every run also checks balance == grant - amount * successes. scope="function"
on get_session commits before the response is sent, so a 200 means a committed
row and a 409 means none. If that check fails, the measurement itself is broken
(a 200 without a row, or a committed row the client never saw a 200 for).

Leaves its workspaces in the dev DB. ledger_entries is ON DELETE RESTRICT, so to
clean up delete the entries first:
    DELETE FROM ledger_entries WHERE workspace_id IN
        (SELECT workspace_id FROM workspaces WHERE workspace_name LIKE 'race-debit-%');
    DELETE FROM workspaces WHERE workspace_name LIKE 'race-debit-%';
"""

import argparse
import statistics
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx


def one_run(client: httpx.Client, concurrency: int, grant: int, amount: int):
    response = client.post(
        "/workspaces/", json={"workspace_name": f"race-debit-{uuid.uuid4().hex[:8]}"}
    )
    response.raise_for_status()
    workspace_id = response.json()["workspace"]["workspace_id"]
    client.post(f"/workspaces/{workspace_id}/credits", json={"amount": grant}).raise_for_status()

    # All threads wait here and are released together, so the debits really overlap
    # instead of trickling in as threads start.
    barrier = threading.Barrier(concurrency)

    def debit(_: int) -> tuple[int | str, float]:
        barrier.wait()
        start = time.perf_counter()
        try:
            response = client.post(
                f"/workspaces/{workspace_id}/debits", json={"amount": amount}
            )
            outcome = response.status_code
        except httpx.HTTPError as exc:
            outcome = type(exc).__name__
        return outcome, (time.perf_counter() - start) * 1000

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(debit, range(concurrency)))
    statuses = Counter(outcome for outcome, _ in results)
    latencies_ms = [ms for _, ms in results]

    balance = client.get(f"/workspaces/{workspace_id}/balance").json()[
        "workspace_credit_balance"
    ]
    return statuses, balance, latencies_ms


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--runs", type=int, default=10)
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--grant", type=int, default=100)
    parser.add_argument("--amount", type=int, default=10)
    args = parser.parse_args()

    correct = args.grant // args.amount
    print(
        f"{args.runs} runs x {args.concurrency} concurrent debits of {args.amount} "
        f"against {args.grant}; correct = {correct} successes, balance {args.grant % args.amount}\n"
    )
    print(f"{'run':>3}  {'200':>4}  {'409':>4}  {'other':>6}  {'balance':>8}  check")

    successes_per_run, negative_runs, broken_runs, other_total = [], 0, 0, Counter()
    all_latencies_ms: list[float] = []
    started = time.perf_counter()
    # One client shared by all threads (httpx.Client is thread-safe); enough
    # connections that the client is never the bottleneck. The long timeout
    # covers requests queueing for one of the server's 10 DB connections.
    limits = httpx.Limits(max_connections=args.concurrency + 5)
    with httpx.Client(base_url=args.base_url, limits=limits, timeout=60) as client:
        for run in range(1, args.runs + 1):
            statuses, balance, latencies_ms = one_run(
                client, args.concurrency, args.grant, args.amount
            )
            all_latencies_ms.extend(latencies_ms)
            successes = statuses.pop(200, 0)
            refused = statuses.pop(409, 0)
            other_total.update(statuses)

            consistent = balance == args.grant - args.amount * successes
            broken_runs += not consistent
            negative_runs += balance < 0
            successes_per_run.append(successes)

            other = sum(statuses.values())
            check = "ok" if consistent else "MISMATCH"
            print(f"{run:>3}  {successes:>4}  {refused:>4}  {other:>6}  {balance:>8}  {check}")

    print(
        f"\nsuccesses: min {min(successes_per_run)}, max {max(successes_per_run)} "
        f"(correct: {correct})"
    )
    print(f"runs that went negative: {negative_runs}/{args.runs}")
    print(f"runs where balance != grant - amount * successes: {broken_runs}/{args.runs}")
    if other_total:
        print(f"other outcomes: {dict(other_total)}")
    # Latency of every debit request (200 and 409 alike), measured by the client:
    # includes queueing for a server thread, a DB connection and, once debits
    # are serialised, the row lock.
    cuts = statistics.quantiles(all_latencies_ms, n=100)
    print(
        f"debit latency ms: p50 {cuts[49]:.0f}, p95 {cuts[94]:.0f}, "
        f"max {max(all_latencies_ms):.0f}  (total wall time {time.perf_counter() - started:.1f} s)"
    )


if __name__ == "__main__":
    main()
