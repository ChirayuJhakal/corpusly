# Observability: logs that follow a document, a health check that tells the truth, traces across the queue

## The problem, measured first
I planted a fault in the running compose stack: the worker's `CELERY_BROKER_URL` pointed at Redis db 2, while the API and beat published to db 1. Then I uploaded a document.

- The upload returned **202**, and the document stayed `pending` for **~5.7 hours**. Nothing reported it.
- **API log:** one uvicorn line, `POST /workspaces/…/documents/ 202`. No document ID. And since stage 8, a 202 doesn't even prove the task was published: a failed publish also returns 202 and leaves recovery to the sweeper.
- **Worker log:** silent, apart from its startup banner. One line of that banner, `transport: redis://…/2`, held the cause.
- **Redis db 1:** 214 messages waiting. One was the document; the rest were `sweep_pending` tasks. The outbox sweeper is itself a task on the same queue, so **the recovery path was stuck behind the same fault**. The row's `updated_at` never moved.
- Finding it took four tools (the logs, `redis-cli` with the right db number and list name, `psql`, the startup banner) and knowledge of the internals. No signal pointed at it, and the diagnosis wasn't completed unaided.

The stage closes that gap with three signals, each of which had to answer something the others can't:

| Signal | Answers | Built with |
|---|---|---|
| Structured logs | *what* happened to this request or document | stdlib `logging`, a JSON formatter, a `ContextVar` |
| Readiness | *whether* the system can do its job right now | `GET /health/ready` |
| Traces | *where the time went*, across processes | OpenTelemetry → Jaeger |

Commits: `4f9e696` (logs), `96019be` (readiness), `3982073` (tracing), `bda85a0` (spans in ingestion, bulk chunk insert).

## Structured logs
- **One JSON object per line** on stdout, written by a ~30-line `JsonFormatter` on the root logger, so uvicorn, Celery and SQLAlchemy lines come out as JSON too. Celery's startup banners stay plain text, because Celery prints them rather than logging them. No logging library: the mechanism fits in one file.
- **A context per request or task,** held in a `ContextVar`. The middleware starts it with the request ID, the auth dependency adds `user_id`, and the formatter merges it into every line. Existing `logger.warning(...)` calls across the code picked up the fields without being edited. A `ContextVar` survives FastAPI's thread pool, because anyio copies the context into the worker thread, and that copy holds the same dict, so `bind()` in a dependency is visible to the middleware's access line.
- **One access line per request:** method, **route template** (so endpoints group), status, `duration_ms`, `workspace_id`, `user_id`, `request_id`. Uvicorn's own access log is off. Passing health checks aren't logged, since compose calls them every 2 s.
- **Across the queue:** `before_task_publish` writes `request_id` into the Celery message headers, and `task_prerun` restores it in the worker together with the task name, task ID, workspace and document. Any publish (an upload, a retry, a sweeper re-enqueue) carries the ID of whatever is running. Tasks started by beat use their own task ID.
- **A client-supplied `X-Request-ID`** is accepted up to 128 characters; anything longer is replaced, since it's untrusted input written into every line.

| One upload, then search the logs | Before | After |
|---|---|---|
| by document ID | 0 worker lines (Celery logs only its own task ID) | `ingest queued`, `document ready`, Celery's success line |
| by request ID | 0 lines anywhere | 4 lines: the 202 (62.7 ms) → `ingest queued` → `document ready`, 10 chunks → task succeeded |

**The break: a test that logs nothing secret failed on its first run.** Signup logged the user's **Argon2 hash**.
- SQLAlchemy's `echo`, on whenever `DEBUG=true` (the local `.env` and test runs), logs every query with its parameter values.
- Its exception messages include the values too, in every environment, so an unhandled database error would have put hashes, emails or document content in the error log.

`create_engine(..., hide_parameters=True)` fixes both. A scan of the rebuilt stack's logs then found no password, token, hash or `.env` secret. This was the second time a library printed a secret here: stage 10's pydantic validation error printed the database password.

**Found while testing:** Alembic's `env.py` reconfigures logging (root level WARNING) when the suite builds its schema, which silently dropped INFO lines in tests. The test fixture sets the level itself; production is unaffected, because migrations run in their own container.

## Readiness
`/health` answered 200 while every request failed (stage 10's start-order break), because it only proves the process is up. `GET /health/ready` checks what the API depends on:

| Status | HTTP | When |
|---|---|---|
| `unavailable` | **503** | database unreachable, or `alembic_version` isn't the code's newest migration |
| `degraded` | 200 | cache down, broker down, **no worker answers**, or a document `pending` for over 600 s |
| `ok` | 200 | — |

```json
{"status": "degraded",
 "checks": {"database": "ok", "pending_documents": 1, "oldest_pending_seconds": 4,
            "cache": "ok", "queue_waiting": 1, "broker": "ok", "workers": 0},
 "problems": ["no worker answered on the broker"]}
```

- **Only the database makes it 503.** The cache fails open and uploads wait for the sweeper, so the API still does its job, and taking it out of service would turn a partial outage into a full one.
- **The schema check** compares against the head revision read from the migration scripts shipped in the image, so an API started before `migrate` (or against the wrong database) says so.
- **Workers:** a Celery `control.ping` on the broker the API publishes to (`limit=1`, 0.5 s timeout). A worker listening anywhere else never answers, which is exactly step 1's fault.
- **600 s for "stuck":** the sweeper re-enqueues after 300 s, so a document pending for two sweep windows means the recovery path isn't working either.
- **Response bodies name the error class** (`UndefinedTable`), never the message, which can contain hostnames or values.
- Compose's API healthcheck now uses `/health/ready`, so "healthy" in `docker compose ps` means something.

| | Before | After |
|---|---|---|
| Step 1's fault (worker on the wrong broker db) | 5.7 h, no signal | `degraded`, `workers: 0`, "no worker answered on the broker", **4 s after the upload** |
| Stage 10's start order (API on an empty database) | "Up", `/health` 200, 72 errors in 20 s | `/health/ready` **503** `UndefinedTable`, Docker **unhealthy**; after `alembic upgrade head`, 200 and healthy |
| Cost per call | — | p50 3.0 ms, p95 3.7 ms; **552 ms** when no worker answers (the ping waits its timeout) |

## Tracing
**Choosing the viewer.** OpenTelemetry only produces spans. The console exporter would have printed them as JSON into the logs, with no new container; **Jaeger** (one dev-only container, UI on 16686) shows them as a waterfall. The question tracing had to answer, where an upload's 2 seconds go, is a waterfall question, so I added Jaeger.

**Setup (`tracing.py`), and why each piece:**
- **A no-op unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set.** Tests and CI run exactly as before. It reads the real environment, not `settings`, because the exporter reads the same variable itself, and the two must not disagree.
- **`BatchSpanProcessor`, not `SimpleSpanProcessor`.** The simple processor sends each span inside the request: an upload with 6 spans would wait for 6 HTTP calls to Jaeger, and a Jaeger outage would stall every request. The batch processor appends to a buffer that a background thread sends; if Jaeger is down, spans are dropped and the app doesn't notice. **Tracing must never slow down or break what it observes.**
- **OTLP over HTTP, not gRPC:** no `grpcio` (a large compiled dependency) in the image.
- **SQLAlchemy on our engine; Redis only on our client.** Global Redis instrumentation also traced kombu's broker connection: **3 traces in a 5 s idle wait**, none tied to a request. A worker waits like that all day. The queue is covered by the Celery instrumentation instead.
- **Celery instrumentation** opens an `apply_async` span when the API publishes and writes `traceparent` into the message headers; the worker continues the same trace. It's the same mechanism as `request_id`, standardised.
- **API:** `FastAPIInstrumentor` with `/health` excluded and ASGI send/receive spans off (4 noise spans per request). The readiness check runs under `suppress_instrumentation()`, because excluding the URL removes the request span, but the check's own SQL and `PING` would otherwise start a trace every 2 s. Checked: ~30 health checks in a minute produced 0 traces.
- **Worker:** set up in `worker_process_init`, inside each forked child. Forking copies memory but not threads, so a batch processor created in the parent would leave every child collecting spans that nothing sends.
- **`trace_id` and `span_id` on every log line** written inside a span. They're left out when no span is active, rather than written as zeros. From any log line, `localhost:16686/trace/<trace_id>` opens the waterfall.

**Two surprises:**
- The SQLAlchemy instrumentation always hooks SQLAlchemy's async API, which needs `greenlet`. SQLAlchemy 2.1 made `greenlet` optional (2.0 installed it), so the import crashed. I added it (1.1 MB) rather than calling the instrumentation's internal classes.
- Jaeger 2.23 removed the old `/api/traces` endpoints, so the scripts use `/api/v3`.

**What one upload looks like:**
```
corpusly-api     POST /workspaces/{workspace_id}/documents/      16 ms
                   SELECT ×2 (role check), INSERT (document)
                   apply_async/ingest_document                   0.7 ms
corpusly-worker      run/ingest_document                         2,069 ms
                       UPDATE (claim) 1.6 ms, SELECT (content) 0.3 ms
                       ingest                                    2,009 ms
                         embed ×10, sequential, 200 ms each
                       UPDATE (ready) 1.7 ms, INSERT (chunks) 3.5 ms
```
Before the manual `ingest` and `embed` spans, those 2 seconds were an unlabelled gap. Now the answer is on the screen: **97% of upload → `ready` is embedding calls made one after another.** The queue wait is 2–5 ms, and the database work is under 10 ms. Making the embeds concurrent would cut it to ~200 ms, but that's a decision for the RAG stage, when the embedding API is real.

**A bug the trace found: one INSERT per chunk.** `chunk_id` is generated by Postgres, so the ORM needed each new ID back and sent one `INSERT … RETURNING` per row. It can't batch them without a sentinel column to match returned rows to objects. Nothing reads those IDs, so the repository now does one bulk `insert(Chunks)` without `RETURNING`:

| Chunks | Before | After |
|---|---|---|
| 10 | 10 statements, 2.8 ms | 1 statement, 2.0 ms |
| 100 | 100 statements, 16.1 ms | 1 statement, 8.3 ms |
| 1,000 | 1,000 statements, 94.3 ms | 1 statement, 49.8 ms |

**Cost.** Same build, tracing on vs off, back to back (40 uploads, 100 list requests):

| | On | Off |
|---|---|---|
| Upload (202), p50 | 11.0 ms | 10.6 ms (within noise) |
| List 20 documents, p50 / p95 | 4.6 / 7.0 ms | 2.8 / 3.8 ms |
| Upload → `ready`, p50 | 2,048 ms | 2,047 ms |

That's about half a millisecond per span: visible on a 3 ms endpoint, invisible on anything slower. The lever, if it matters, is sampling (`OTEL_TRACES_SAMPLER`, `OTEL_TRACES_SAMPLER_ARG`), with no code change. The image grew from 418 MB to 442 MB.

## Following one document now
```
"my upload is stuck"
  → GET /health/ready              → is anything broken right now? (workers: 0, a document pending 900 s)
  → logs, search document_id       → the worker's lines: claimed? failed, with what reason? how many attempts?
  → trace_id from any of them      → localhost:16686/trace/<id>: where the time went, API and worker together
  → request_id                     → every line of the original request
```

## Costs and open items
- **No metrics.** The compressed plan dropped Prometheus: request rate, error rate and latency over time, and queue depth as a time series. Readiness gives the *current* queue state, and the access lines carry `duration_ms`, but nothing aggregates them or alerts. Deploy and load testing will show whether that's needed.
- **Nothing pages anyone.** `degraded` is visible to whoever asks; no alerting exists.
- **Readiness says *that* no worker answers, not *why*.** Step 1's cause still lives in the worker's startup line.
- **The queue length reads Celery's Redis list by name** (`celery`); a renamed or second queue needs a change.
- **One warning per request during a Redis outage** (stage 7) is still unthrottled.
- **Jaeger keeps traces in memory**, and they're lost on restart. That's fine for dev; production needs a decision (deploy stage).
- **Celery's startup banners are plain text,** and its "task received" line has no request ID (it's written before the task starts).
- **Embeds run sequentially**; concurrency belongs to the RAG stage.
