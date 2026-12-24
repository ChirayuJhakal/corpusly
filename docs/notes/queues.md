# Queues: async ingestion, claims, retries, crash recovery, the lost enqueue

## What this stage closes
Before it, `POST /documents` did the slow work (chunking and a simulated embedding call per chunk) inside the request. Ten concurrent uploads took down every other route.

Now:
- the upload returns **202 `pending`** at once, and a Celery worker ingests in the background;
- exactly one worker processes a document, however often its message is delivered;
- transient failures retry with backoff, and permanent ones end in `failed` with a reason;
- a worker killed mid-document doesn't strand it;
- a job lost between the commit and the broker is found and sent again.

Commits: `002baba` (sync measurement, data model, queue, claim), `8a4cc6a` (retries, failures, lease + fencing token, broker on db 1), `a4db3f6` (lost enqueue: 202 + sweeper).

## The problem, measured
`ingestion.py` stands in for the embedding API: 500-character chunks and 0.2 s per chunk, so a 25,000-character document takes 10 s. `scripts/load_sync_ingest.py` sends N concurrent uploads while a prober starts a `GET /auth/me` every 100 ms.

| Concurrent 10 s uploads (in the request) | `GET /auth/me` |
|---|---|
| 5 | p50 25 ms, unaffected |
| 10 | **p50 52.6 s**, max 61.8 s; 98 of 99 probes over 1 s; **49 of 99 returned 500** (`QueuePool limit of size 4 overflow 6 reached … timeout 30.00`); `/health` stopped answering; recovered ~50 s after the uploads finished |
| 15 | 44 successes, **786 × 500**; never recovered, needed `kill -9` |

The cause is the stage 5 threadpool/pool deadlock. Each upload held a DB connection for 10 s. The probes took every remaining thread while waiting for a connection, and the uploads then needed a thread for their next step or their teardown. Only the 30 s pool timeout broke it.

## The flow
```
POST  → INSERT document (pending) → COMMIT → after commit: publish {workspace_id, document_id} → 202
worker: T1 claim + read content → COMMIT
        ingest (10 s, no transaction, no connection)
        T2 mark_ready (fenced) + insert chunks → COMMIT
client polls GET /documents/{id}: pending → processing → ready | failed
```

- **Messages carry ids only.** The row is the truth; the worker reads the content itself. A message carrying content could go stale, and it would sit in Redis.
- **Publish after the commit,** through the same `after_commit(session, action)` hook the balance cache uses (renamed from `invalidate_on_commit`). Published before the commit, a fast worker's claim can't see the uncommitted row, so it skips and acks, and the document commits with no job.
- **Broker:** Redis db 1, kept apart from the cache and rate limits on db 0. Tests use `memory://`.

| Same load script, after | `GET /auth/me` | Uploads | All ingested after |
|---|---|---|---|
| 15 uploads | p50 23 ms, p95 37 ms, max 91 ms, 0 errors | 202 in 0.1 s | 21.1 s |
| 40 uploads | p50 25 ms, p95 35 ms, max 142 ms, 0 errors | 202 in 0.1–0.2 s | 41.4 s |

The work didn't get cheaper; it moved. Ingestion time now grows with the queue (11 worker processes, so 15 documents take 2 rounds and 40 take 4), and the API stays responsive.

## Data model
- `documents.content` (never returned by the API), `documents.error`, `claimed_at`, `claim_token`.
- `chunks`: `UNIQUE (document_id, chunk_index)`, `CHECK (chunk_index >= 0)`.
- **Composite FK `(workspace_id, document_id) → documents`** (with `UNIQUE (workspace_id, document_id)` on documents to point at). A chunk carries `workspace_id` so later stages can filter by tenant without a join. A plain FK on `document_id` would let a chunk claim any workspace; the composite one makes the pair match its document's.

Broken in psql on purpose: a chunk with another workspace's id → `violates foreign key constraint "fk_chunks_workspace_id_document_id_documents"`; a duplicate `(document_id, chunk_index)` → unique violation; `chunk_index = -1` → check violation.

## The claim: one worker per document
```sql
UPDATE documents SET document_status = 'processing', claimed_at = now(), claim_token = gen_random_uuid()
WHERE workspace_id = :ws AND document_id = :doc
  AND (document_status = 'pending' OR (document_status = 'processing' AND claimed_at < now() - :lease))
RETURNING claim_token;
```
Two workers with the same job: the first `UPDATE` locks the row; the second waits, re-checks its `WHERE` against the committed row, sees `processing`, and changes 0 rows. The `WHERE` is the lock. It's the same compare-and-set as the stage 5 idempotency lookup.

**Why the claim is its own short transaction** rather than one transaction around everything:

| | One transaction | Claim, commit, then work |
|---|---|---|
| A second worker | blocks ~10 s on the row lock, holding its own connection | gets 0 rows at once |
| A polling client | never sees `processing` (uncommitted) | sees `processing` |
| DB connection during the 10 s | held `idle in transaction` by every running task | none |
| Worker crash | rolls back to `pending` | stuck in `processing` (the lease handles it) |

The third row is the stage's lesson again: **never hold a database resource across slow non-database work.** With 11 processes, that would be 11 idle connections out of `max_connections = 100`, shared with every API process.

Tests: `test_concurrent_claims_have_one_winner` (two threads, one barrier); `test_no_db_connection_is_held_during_ingest` (`engine.pool.checkedout() == 0` inside `ingest`).

## Retries and failures

| Outcome | Status write | Then |
|---|---|---|
| Transient error, attempts left | `processing → pending` (`release`) | `self.retry(countdown = min(2^n, 60) × uniform(0.5, 1.5))` |
| Transient error, 6th attempt | `processing → failed`, "…; gave up after 6 attempts" | stop |
| Permanent error | `processing → failed`, the reason | stop |

- **Release before retrying.** The retry starts with a claim, and a claim only takes `pending`. A document left `processing` (or set `failed`) would make every retry skip.
- **`failed` means final.** During retries the client sees `pending` again, so it never stops polling too early.
- **Jitter:** when the embedding API goes down, every running task fails at once. Without jitter they all retry at the same instants and hit the recovering API together.
- **`mark_ready` clears `error`,** so a document that recovers doesn't keep an old reason.

Errors are simulated by content starting `FAIL_TRANSIENT` / `FAIL_PERMANENT`, so a real worker process can be made to fail.

Real worker, three uploads together: permanent → `failed` at 0.1 s; normal → `ready` at 0.7 s; transient → retries in 1.0, 2.0, 5.7, 11.0, 22.6 s (base 1, 2, 4, 8, 16) → `failed` at 42.5 s.

## A worker killed mid-document
**Before:** Celery acks a message when a worker *receives* it. `kill -9` the worker 5 s into a 10 s ingest, restart it: the document is `processing` 161 s later and counting, and the restarted worker received 0 tasks. The broker had deleted the message, so nothing anywhere knew the job was unfinished.

**Three pieces fix it:**
1. **`acks_late=True`, `reject_on_worker_lost=True`.** The ack comes after the task returns. A dead child process gets its message requeued by the main process at once. A dead machine leaves it in Redis's unacked set until the `visibility_timeout` (300 s) puts it back. The cost: every job can now run twice.
2. **The lease (`claimed_at`).** The redelivered job's claim finds `processing`. A lease lets it tell a live claim from a dead one: `processing` with `claimed_at` older than 60 s can be taken over. A lease can't tell dead from slow, only "not finished in time".
3. **The fencing token (`claim_token`).** If a slow-but-alive worker A loses its lease to B, A must not write. Every later write (`mark_ready`, `release`, `fail`) is `WHERE … AND claim_token = :mine`. Without the fence, A at 90 s would write its chunks and mark B's document `ready`, and B at 150 s would hit a unique violation logged as "deleted". Or A's `release` would set `pending` while B works, and a third worker would join.

**Order inside T2: `mark_ready` first, chunks second.** The fenced `UPDATE` checks ownership and locks the row until commit, so nobody can reclaim between the check and the insert. On 0 rows the worker stops before writing anything. A deleted document also gives 0 rows, so the earlier `ForeignKeyViolation` on chunks for a deleted document can't happen any more.

**A trap:** with `acks_late`, a claim that skips "because someone else has it" acks the message. If the message was redelivered while the lease was still live (a dead child process is requeued within seconds), the job would vanish. So a claim that finds a live lease schedules a fresh message for when the lease expires (`countdown = remaining + 1`). It's a new message, so it doesn't use the transient-retry budget. The settings constraint is **visibility timeout > lease** and **> the longest retry countdown (90 s)**.

**After** (lease 20 s, visibility timeout 60 s):

| Killed 5 s into the ingest | Result |
|---|---|
| The whole worker (main process + child), then restarted | redelivered, reclaimed with a new token at 98 s, `ready` with 50 chunks at **107 s** |
| Only the child process | requeued at once → "leased by another worker, checking again in 15 s" → reclaimed at 21 s → `ready` at **32 s** |

With the defaults (lease 60 s, visibility timeout 300 s), recovery takes about lease + ingest when only a child dies, and 5+ minutes when the whole machine dies.

## The enqueue lost after commit
**Before:** the server's broker was pointed at a dead port, with a healthy worker on the real one. `POST` → **500 in 705 ms**: `kombu.exceptions.OperationalError` raised in `get_session`'s teardown (`cleanup_post_commit` only caught `RedisError`). The row had committed. The client's retry → 500 and a **second document**. Both were `pending` 2 minutes later, and the worker had received 0 tasks.

This is the **dual-write problem.** The Postgres commit and the Redis publish are two systems with no transaction spanning both, so whichever happens second can fail after the first. Publishing first doesn't help, because the worker can then run before the commit.

**The `pending` row is the outbox.** It commits atomically with the document (it *is* the document) and stays `pending` until a worker claims it. A lost message leaves exactly one trace: a document `pending` for too long.
- **The request:** `cleanup_post_commit` also catches the broker error and logs it, and the upload returns 202.
- **Publish fails fast.** Measured per failed publish, first call / later calls:

  | Option | Time |
  |---|---|
  | `retry=False` | **6,060 / 6,030 ms** |
  | default retry policy | 638 / 615 ms |
  | `retry_policy={"max_retries": 0}` | **27 / 1 ms** |

  `retry=False` is the slowest. It probably goes through redis-py's own connect retries instead of Celery's (not confirmed).
- **The sweeper:** `sweep_pending`, run by `celery beat` every 60 s:
  ```sql
  UPDATE documents SET updated_at = now()
  WHERE document_id IN (SELECT document_id FROM documents
                        WHERE document_status = 'pending' AND updated_at < now() - interval '5 minutes'
                        ORDER BY updated_at LIMIT 100 FOR UPDATE SKIP LOCKED)
    AND document_status = 'pending'
  RETURNING workspace_id, document_id;
  ```
  Commit, then publish each row; on a broker error, stop and leave the rest for the next sweep.
  - **Touching `updated_at`** means a document is re-sent at most once per threshold. Without it, a 1-hour worker outage would put 60 copies of every waiting document on the queue.
  - **One `UPDATE … RETURNING`, not `SELECT` then `UPDATE`:** two sweeps at once can't both take a row.
  - **Threshold 5 minutes**, against a minimum of 90 s (the longest retry countdown: a released document already has its retry scheduled), plus margin for backlog. Too low only wastes work, because the claim makes duplicates harmless; too high only delays recovery.
  - **`updated_at`, not `created_at`,** because `release` moves it. A document retrying for 3 minutes isn't lost.
  - **`expires` = interval on the sweep task,** so sweeps that pile up while no worker runs are discarded instead of all running at once.
  - **Across all workspaces,** deliberately: a system job, not a request. The repository method says so in its name (`touch_stale_pending_all_workspaces`) and no route calls it.
  - **Partial index** `(updated_at) WHERE document_status = 'pending'`: the plan is an `Index Scan using ix_documents_pending_updated_at`, so the sweep's cost doesn't grow with finished documents.
- **Not the same as "no workers running".** With the broker up and every worker down, the message waits in the queue with no timeout, and the document is a backlog, not lost. The visibility timeout only covers messages a worker took and never acked. The sweeper also covers a Redis restart without persistence, which empties the queue.

**After** (threshold 20 s, sweep every 10 s, run against `corpusly_test`): `POST` with the broker down → **202 in 110 ms, then 9 ms**. With worker and beat started, both documents were swept exactly once and were `ready` **39 s after upload**, 50 chunks each.

## Delivery guarantees, in one place
- Messages are **at least once**: early ack is gone, and redelivery, retries and sweeps all send duplicates.
- Every consumer step is safe to repeat: the claim (one winner), the fence (only the current owner writes), chunks and `ready` in one transaction.
- **Postgres is the truth; the queue is a nudge.** Anything a lost or duplicated message could break is decided by the row.

## Tests
- `tests/test_ingestion.py` (29 tests): claims, concurrency, tenant scope, no connection held during the work, retries and final failure, release before retry, a deleted document, backoff bounds, lease expiry, the fence, a lost lease writing nothing, a live lease rescheduled.
- `tests/test_sweeper.py` (8 tests): 202 with the broker down, re-sent once, fresh / `processing` / `ready` / `failed` ignored, every workspace covered, oldest first in batches, old finished rows not using up the batch, a broker outage during a sweep, the beat entry and its expiry.
- In both files, every bug put back fails its test (23 bugs across steps 4–8: 4, 7, 5 and 7). One survivor ("the sweep's subquery ignores status", hidden by the outer `UPDATE`'s check) turned out to be a real batching bug and got its own test.
- Direct calls and `.apply()` run tasks in-process; `.apply()` runs retries at once, with no countdown.

## Found while building it
- The first worker version nested T2 inside T1. T2's `mark_ready` waits on T1's row lock, and T1 can't commit until T2's `with` finishes: a deadlock between two connections that Postgres can't detect, because the waiting is in our own Python thread.
- `.values(Documents.document_status == …)` (a comparison, not an assignment) and `scalars()` on an `UPDATE` without `RETURNING`.
- `claimed_at + 60` (Postgres has no `timestamptz + integer`); a tuple instead of `and_()` inside `or_()`.
- `task_reject_on_worker_lost=True` on the decorator silently does nothing: the task option is `reject_on_worker_lost`; the other name is the app setting.
- `TRANSIENT_ERRORS` listed SQLAlchemy errors, but the failure being modelled was the embedding API's, and `OperationalError` also covers permanent problems like a wrong password.
- The load script deleted its workspace while tasks were running: 11 in-flight tasks failed with `ForeignKeyViolation`. That led to the deleted-document handling.
- The broker was on db 0 with the cache, so every earlier queue-length check read the wrong database.

## Costs and open items
- **`POST /documents` has no `Idempotency-Key`.** The 500 is gone, so clients no longer retry because of it, but a connection dropped after the commit still produces a duplicate on retry.
- **Fault injection in production code:** content starting `FAIL_TRANSIENT` / `FAIL_PERMANENT` fails on purpose. Gate it behind a setting, or remove it when the real embedding API arrives.
- **The lease is fixed at 60 s.** A document that legitimately takes longer is stolen by a second worker and processed twice, safely because of the fence, but wastefully. A heartbeat that renews the lease during the work is the fix if documents grow.
- **Recovery after a whole machine dies takes 5+ minutes** (the visibility timeout). Lowering it is bounded below by the lease and the longest retry countdown.
- **No visibility into the queue:** queue length, age of the oldest `pending`, and the failure rate belong to the observability stage. A stalled queue is currently silent.
- **The dev DB's seed data:** 4,939 `pending` rows with empty content would be swept and turned `ready` by beat on dev. Its 5,013 seeded `processing` rows have `claimed_at` `NULL`, so a claim never reclaims them (`NULL < x` is not true). Real rows always have `claimed_at`.
- **Redis persistence** isn't configured. Without RDB/AOF, a Redis restart empties the queue; the sweeper recovers it within the threshold.
- Celery 5.7 warns that `worker_cancel_long_running_tasks_on_connection_loss` defaults to true in 6.0; worth deciding before upgrading.
- `scripts/load_sync_ingest.py` now measures both modes, so the name is out of date.
