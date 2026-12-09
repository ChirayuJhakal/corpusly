# Credit ledger: concurrent debits, row lock vs SERIALIZABLE, idempotency

## The invariant
`ledger_entries` is append-only: a grant is a positive row, a debit a negative row, and a workspace's balance is `SUM(amount)`. It is never stored. **The balance must never go negative**, even under concurrent debits.

No constraint can enforce that. A `CHECK` sees one row, and "the sum of this workspace's rows ≥ 0" spans many. So the application enforces it, inside a transaction, and the question is which concurrency control makes that check true at the moment of the INSERT.

Schema (migrations `b17f27db145c`, `703ec934c52c`):
- `amount BIGINT`: integer credits, never float.
- `CHECK` that the sign matches `entry_type` (grant > 0, debit < 0).
- FK to `workspaces` with `ON DELETE RESTRICT`: deleting a workspace must not silently delete its money history.
- `CHECK` that every debit carries an `idempotency_key`, plus `UNIQUE (idempotency_key, workspace_id)`.
- Index on `workspace_id`.

## The bug: check-then-act, naive version (`a003696`)
```
A: SELECT SUM(amount) → 100     B: SELECT SUM(amount) → 100
A: 100 ≥ 10, INSERT -10          B: 100 ≥ 10, INSERT -10
A: COMMIT                        B: COMMIT          → both succeed on the same 100
```
At READ COMMITTED, both reads see the same committed state and neither sees the other's uncommitted row.

REPEATABLE READ doesn't help either. It only aborts a transaction that **updates a row** another transaction changed. Here both transactions **insert new rows** and touch no shared row, so nothing conflicts. This anomaly is called write skew.

## Setup
- `scripts/race_debits.py`:
  - each run creates a fresh workspace and grants 100 credits;
  - N threads wait on a `threading.Barrier` so the debits are sent at the same moment, each debiting 10;
  - it then reads the balance.
- Correct result: exactly 10 successes and a final balance of 0.
- Self-check on every run: `balance == grant - amount × (debits written)`.
  - This holds because `get_session` uses `scope="function"`, so the commit happens before the response is sent: a 200 means a committed row.
  - If it fails, the measurement is broken, not the ledger.
- "Widened": `scripts/serve_widened.py` sleeps 200 ms after the balance read, inside the transaction, so the race happens on every run instead of by chance. No project code is changed; the wrapper is applied in-process.

## Results

### Before: naive debit
| Window | Runs × concurrency | Successes per run (correct: 10) | Runs that went negative |
|---|---|---|---|
| natural | 10 × 50 | 12–18 | **10/10** |
| widened 200 ms | 10 × 40 | 13–18 | **10/10** |

The race doesn't need the widened window: at natural timing, every run already overspent.

Why the count stops near 10 + 10 rather than 50: only 10 requests hold a DB connection at a time (`pool_size=4, max_overflow=6`). The first wave of up to 10 all read 100 and all succeed. Later requests read a balance that already includes committed debits.

### Fix 1: pessimistic lock (`064e663`, shipped)
`debit` starts with `SELECT … FROM workspaces WHERE workspace_id = :id FOR UPDATE`, and only then reads the balance.

- **Why the workspace row:**
  - It always exists, even before the first ledger entry, so there is always something to lock.
  - It is one row however long the ledger grows.
  - Locking ledger rows would miss a workspace with no rows yet, and locking every row would grow with history.
- **Why the read after the lock is correct at READ COMMITTED:** each statement takes a fresh snapshot, so once B gets the lock, its `SUM` sees A's committed debit.
- **Who waits:** only other `FOR UPDATE` callers on the same workspace. A plain `GET /balance` doesn't wait, and debits on other workspaces never do.

| Window | Runs × concurrency | Wrong results | p50 | p95 | max | Wall time |
|---|---|---|---|---|---|---|
| natural | 10 × 40 | **0/10** | 102 ms | 148 ms | 163 ms | 1.6 s |
| widened 200 ms | 10 × 40 | **0/10** | 4258 ms | 7987 ms | 8403 ms | 85.9 s |
| 40 different workspaces, 1 debit each | 3 × 40 | 0 (120/120 succeeded) | — | — | — | — |

The widened row shows the lock's cost: debits on one workspace run one at a time, so the last of 40 waits behind 39 × 200 ms. One request in the widened run failed with an httpx `ReadError`, most likely a stale keep-alive connection on the client side. The balance check still held, so no money moved.

### Fix 2: SERIALIZABLE + retry (`e8863cb`, replaced)
The same naive check-then-insert, run at `SERIALIZABLE`. Postgres tracks what each transaction read (predicate locks). When one transaction's read would be invalidated by another's committed write, it aborts one of them with 40001, and the debit retries in a **new** transaction.

This needed its own session outside session-per-request: an aborted transaction can't be retried, and the 40001 can come at `COMMIT`. On top of that: exponential backoff with full jitter (`uniform(0, min(200, 10 × 2^(n−1)))` ms), at most 5 attempts, and a 503 with `Retry-After` when the attempts run out.

| Variant (natural, 40 concurrent, 3 runs) | Retries per 120 debits | Failed (503) | p95 |
|---|---|---|---|
| no backoff | 152 (by attempt: 85 / 39 / 20 / 8) | 2–15 per set | 154–183 ms |
| full-jitter backoff | 159 | **0** | 158 ms |
| 40 **different** workspaces, 1 debit each | **72** | 0 | — |

- Backoff didn't reduce the retry count. It spread the retries out, so the losers stopped colliding with each other again and none needed a fourth retry.
- **False aborts:** the 72 retries happened with no real conflict at all. Predicate locks are tracked on index and heap **pages**, not exact rows. Debits on different workspaces read and write the same few pages, so Postgres can't prove they're independent and aborts one to be safe.
- The planned 10-run measurement for this variant was skipped; these are 3-run checks.

### Decision: the row lock
| | Row lock | SERIALIZABLE |
|---|---|---|
| Wrong results | 0 | 0 |
| Same-workspace contention | waits, every request succeeds | retries, can run out (503) |
| Different workspaces | never wait | 72 false aborts per 120 |
| Code change | one statement | own transaction, retry loop, backoff, 503 |
| Protects | only code that takes the lock | only transactions also at SERIALIZABLE |

The contested resource is one known row: a workspace's balance. A lock queues everyone and succeeds, with no wasted work. SERIALIZABLE earns its cost when an invariant spans many rows or tables and there is no single natural row to lock.

**Costs accepted:**
- Same-workspace debits are serialised, and each waiter holds a pool connection while it waits. Keep the locked section short, and never put an external call (LLM, payment) inside it.
- Every future writer to the ledger must take the same lock.
- One lock per transaction means no deadlock between debits. A future transfer between two workspaces would lock two rows and must lock them in a consistent order (e.g. by `workspace_id`).

## Found on the way: threadpool vs connection pool deadlock
With the widened window at 50 concurrent requests, the naive debit returned **500s** after exactly 30 s (`QueuePool limit of size 4 overflow 6 reached … timed out`).

- **Cause:**
  - FastAPI runs sync endpoints and their dependencies on anyio's threadpool of **40 threads**; the engine allows **10 connections**.
  - A request that has finished its work still needs a thread to run `get_session`'s teardown (the COMMIT that gives the connection back).
  - With ≥ 50 requests, all 40 threads can be taken by requests *waiting for a connection*. The 10 requests holding connections then can't get a thread to commit and release them.
  - Nobody moves until `pool_timeout` (30 s) expires.

| Widened, naive | 500s per run | Wall time |
|---|---|---|
| 40 concurrent | 0 | 3.6 s |
| 45 concurrent | 0 | 4.2 s |
| 50 concurrent | ~30 | 92 s |
| 60 concurrent | ~30 | 93 s |

- **Tipping point:** the threshold is threads + connections = 50.
- **With the lock at natural timing:** 50 concurrent gave 93 `QueuePool` timeouts. The lock makes requests hold connections longer, so the same deadlock appears without any widening.
- **What it means:** all race measurements above use 40 concurrent requests for this reason. A bigger pool only moves the threshold, and the real fix belongs to the load-testing stage.

## Idempotency key (`1a63ab8`)
A client that times out and retries a debit must not be charged twice.

- **Header:** `Idempotency-Key` is required on `POST /debits`: a missing or empty key gets 422 from FastAPI before the code runs.
  - It is required because the server can't generate a key for a request it can't tell is a retry.
  - The `CHECK` makes the database refuse a keyless debit too.
- **Replay** (same key, same amount): 200 with the **original** entry, same `entry_id`, no new row. The client can't tell whether its first attempt landed, so a 409 would be ambiguous.
- **Same key, different amount:** 422. The request is malformed, not a conflict with the current state.
- **Scope:** `UNIQUE (idempotency_key, workspace_id)`, per workspace. A global key would let one tenant's key collide with another's, and leak that it exists.
- **Order:** lock → look up the key → balance check → insert.
  - The lookup must come **after** the lock. A retry that arrives while the original is still in flight waits on the lock, then finds the committed row and replays it.
  - The lookup also comes before the balance check. A retry of a debit that spent the last credits must replay (200), not be judged as a new debit (409).
- **Migration:** existing debits were backfilled with `legacy-<entry_id>` before adding the `CHECK`. Without the backfill, `ALTER TABLE … ADD CONSTRAINT` failed: `check constraint "ck_ledger_entries_debit_has_idempotency_key" … is violated by some row` (1,799 keyless debits in the dev DB). Alembic autogenerate also missed the `CHECK` entirely; it doesn't detect check constraints, so it was added by hand.

### Gate 3: 40 concurrent retries of one debit
`race_debits.py --same-key`, 10 runs × 40 concurrent requests, natural timing:

| Code | 200s per run | 500s (total) | Debits written per run | Balance correct |
|---|---|---|---|---|
| Different keys (control) | 10 | 0 | 10 | 10/10 |
| Same key, lookup after lock (shipped) | 40 | 0 | **1** | 10/10 |
| Same key, lookup **before** lock | 35–40 | **24** | **1** | 10/10 |

The "before" row came from a scratch server with the lookup moved above `FOR UPDATE`; no project code was changed. All 24 failures were `UniqueViolation` on `uq_ledger_entries_workspace_id_idempotency_key`.

**The UNIQUE constraint protects the money; the lock order protects the response.** With the lookup in the wrong place, the duplicate debit was still refused, but the client got a 500 instead of its replay.

**Open question:** I expected about 39 × 500 per run (everyone looks up first, finds nothing, then queues), but saw 0–5. Why did most requests still get a correct 200?

## Tests
`tests/test_ledger.py`, 19 tests in the suite in all:
- balance 0 for a new workspace;
- grant then debit;
- a refused debit writes nothing, and debiting exactly the balance is allowed;
- 422 for an amount ≤ 0;
- 404 for an unknown workspace;
- tenant scoping;
- a replay returns the same entry and debits once;
- a replay after the balance is spent still gets 200;
- same key with a different amount gets 422;
- the same key in another workspace is a new debit;
- a missing or empty key gets 422.

Checked by putting the bugs back: comparing `amount` without the sign fails the two replay tests, and dropping the `workspace_id` filter from the key lookup fails the per-workspace test. Concurrency is measured by `scripts/race_debits.py`, not pytest, because `TestClient` sends one request at a time.
