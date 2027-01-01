# Progress log

Last updated: 2026-12-30. **AI phase started: stage A1 (LLM call layer).** Deploy (stage 12) paused after step 1/9, blocked on a payment card; load testing paused with it. Stage 11 (observability) done. Stage 10 done (CI gate skipped). Stage 9 (testing) deferred.

## Done

### Stage 2: FastAPI + in-memory storage
- Endpoints: `POST /workspaces/`, `GET /workspaces/{id}`, and documents `GET` list (limit/offset), `POST`, `GET /{id}`, `PATCH /{id}` under `/workspaces/{workspace_id}/documents`.
- Repository layer (`src/corpusly/repositories/`): store injected via `__init__`; every document method takes `workspace_id`; cross-tenant access returns `None` → 404; copy-on-read with `model_copy()`.
- Composition root (`src/corpusly/dependencies.py`): providers `get_workspace_repository` / `get_document_repository` plus `Annotated` aliases. This file and the repositories are the seam the Postgres port replaces.
- Request-ID middleware, `/health`.
- Review: `docs/week-02-review.md` (3 rounds).

### Test safety net (Phases A–E)
- **A, isolation:** `tests/conftest.py` gives a fresh store per test via `app.dependency_overrides` keyed by the provider function and clears them after. Two broken versions observed (no overrides → 409 leak; string keys → override ignored). Note: `docs/notes/dependency-override-keys.md`.
- **B, tenant test:** `test_cross_tenant_workspace_patch` uses real tenants A/B, 404 both ways, and checks the effect after a cross-tenant PATCH. Items 4–7 skipped (time).
- **C, extra tests:** skipped (optional).
- **D, mutation-tested** the existing tests.
- **E, event-loop experiment:** 3 concurrent requests with a 2s sleep: async + `time.sleep` 6.11s, `def` + `time.sleep` 2.06s, async + `asyncio.sleep` 2.09s. `/health` 5.72s while the loop was blocked. Threadpool cap: 40 concurrent → 2.34s, 41 → 4.08s. Note: `docs/notes/event-loop-blocking.md`.

### Stage 3: Postgres integration (raw SQL, psycopg 3)
- **Step 1, done.** Role `corpusly` (LOGIN; no superuser/createdb/createrole). Databases `corpusly` and `corpusly_test`, both owned by `corpusly`. Local `pg_hba.conf` is `trust`, so passwords are not checked locally.
- **Step 2, done.** `db/schema.sql`: uuid PKs via `gen_random_uuid()`, `text` names, `timestamptz` with `DEFAULT now()`, `UNIQUE(workspace_name)`, FK `documents.workspace_id ... ON DELETE CASCADE` (justified: no business need to keep a deleted workspace's documents; the future `credit_ledger` must NOT cascade), column `document_status` of ENUM `document_status_enum`. Re-runnable (drops tables, then the type). Loaded into `corpusly` and `corpusly_test`, owned by `corpusly`. The API field stays `status`; the repository SQL must alias `document_status AS status` (Step 6).
- **Step 2 gate 3: constraint violations, observed** (SQLSTATE codes are what Step 7 will catch):

  | Violation | Error | SQLSTATE / psycopg class |
  |---|---|---|
  | duplicate `workspace_name` | `duplicate key value violates unique constraint "workspaces_workspace_name_key"` | 23505 `UniqueViolation` |
  | document with non-existent `workspace_id` | `insert or update on table "documents" violates foreign key constraint "documents_workspace_id_fkey"` | 23503 `ForeignKeyViolation` |
  | NULL `document_name` / `workspace_name` | `null value in column "document_name" of relation "documents" violates not-null constraint` | 23502 `NotNullViolation` |
  | status `'banana'` | `invalid input value for enum document_status_enum: "banana"` | 22P02 `InvalidTextRepresentation` |
  | over-length name (old `varchar(225)`) | `value too long for type character varying(225)` | 22001 `StringDataRightTruncation` |

- **Step 3, done.** `Settings` lives in `src/corpusly/config.py` (a leaf module that imports nothing from `corpusly`, so `main.py` and `dependencies.py` can both import it without a cycle) with module-level `settings = Settings()`. `database_url: str` is required; the real value is in `.env`; `.env.example` shows the URL format with a `CHANGE_ME` password. `python-dotenv` and `load_dotenv()` removed (it stays in `uv.lock` as a transitive dependency of pydantic-settings). Observed:
  - `.env` missing → app fails at import: `ValidationError ... database_url Field required`. That fail-fast is intended.
  - Shell `DATABASE_URL` set **and** `.env` present → **the shell value wins**. pydantic-settings precedence: init kwargs > environment variables > `.env` file > defaults. (The prediction was that `.env` wins; it doesn't.)
- **Step 4, done.** `psycopg[binary,pool]` added. `[binary]` = precompiled wheel bundling libpq; `[pool]` = `psycopg_pool`. Smoke test (run on `corpusly_test`):
  - `uuid` columns come back as `uuid.UUID`, not `str` (prediction was `str`). Pydantic v2 `str` fields reject it ("Input should be a valid string"), so the repositories must convert with `str(...)` in Step 6, keeping the models unchanged.
  - `timestamptz` comes back as a timezone-aware `datetime`.
  - `connect()` then `close()` without `commit()` → row discarded (implicit BEGIN; psycopg isn't autocommit).
  - `with psycopg.connect(...)` without `commit()` → row saved (commits on clean exit, rolls back on exception).
- **Concept note:** `docs/notes/connections-pools-transactions.md`: one pool per process, one connection per request, one transaction per request. Covers connection cost, MVCC, locks, the aborted-transaction state, pool mechanics and sizing, and the FastAPI mapping. Includes a two-terminal psql exercise and three check questions (not yet answered).

- **Step 5, done** (commit `53c0ebc`). Connection lifetime: one pool per process, one connection and one transaction per request.
  - Pool created in `lifespan` (`main.py`): `ConnectionPool(..., min_size=4, max_size=10, open=False, kwargs={"row_factory": dict_row})`, `pool.open(wait=True)`, stored as `app.state.db_pool`, `pool.close()` after `yield`.
  - `get_db_connection(request)` in `dependencies.py`: sync `def` generator, `with request.app.state.db_pool.connection() as conn: yield conn` (commit on clean exit, rollback on exception, connection returned to the pool). Alias `ConnectionFromPool = Annotated[Connection, Depends(get_db_connection, scope="function")]`.
  - Observed: server up → 4 `idle` rows in `pg_stat_activity` (= `min_size`); after Ctrl+C → 0. 10 sequential requests → **4 distinct backend pids**, reused and rotated.
  - A pool built at module level made `pytest` hang 30s with `PoolTimeout` while Postgres was stopped. Moving it into `lifespan` fixed that. A closed psycopg pool can't be reopened, so a module-level pool would also break a second lifespan run.
  - **Pool sizing:** `max_size=10` = at most 10 requests hold a DB connection at once per process; requests 11–40 of the 40-thread threadpool wait up to 30s, then `PoolTimeout`. Constraint: workers × `max_size` < `max_connections` (100).
  - **Circular import fixed:** repositories imported `ConnectionFromPool` from `dependencies.py`, which imports the repositories. Fix: repositories type `conn: psycopg.Connection` and know nothing about FastAPI. Direction: routes → dependencies (composition root) → repositories → models/psycopg.
- **Step 6, done** (commit `3d68515`). Both repositories on raw SQL.
  - `%s` parameters only; explicit column lists with `RETURNING` for DB-generated ids and timestamps.
  - Rows come back as dicts (pool-level `row_factory=dict_row`) and are mapped by `_to_workspace` / `_to_document`, which convert `UUID` → `str`. The first POST returned a 500 (`ValidationError ... input_type=tuple`) because the raw tuple reached the model; the crash also proved rollback (no row saved).
  - Every document query is scoped `WHERE workspace_id = %s`; another tenant's document is simply not found → 404.
  - `document_status AS status` in every query keeps the API field name.
  - PATCH is one `UPDATE ... SET col = COALESCE(%s, col), updated_at = now() ... RETURNING`; no matched row → 404 (wrong id or other tenant).
  - Pagination: `ORDER BY created_at, document_id LIMIT %s OFFSET %s` (tie-breaker for rows sharing `created_at`).
  - **Edge validation:** `GET /workspaces/abc` gave a 500 (22P02, aborted transaction). Path ids are now typed `UUID` → 422 before any SQL runs, on all 5 routes. Document status is a `Literal[...]` → `banana` gives 422.
  - Verified with curl + psql: create/get, persistence across restart, duplicate → 409, random uuid → 404, cross-tenant 404s, partial PATCH keeps the other field, POST into missing workspace → 404, CASCADE deletes documents, both repositories share one connection per request (`use_cache=True`).
- **Step 7, done** (commit `1a0e152`). `UniqueViolation` → domain error `WorkspaceNameTaken` (`corpusly/errors.py`) → 409; routes never import psycopg. The `get_by_name` pre-check was removed: the UNIQUE constraint decides.
  - Gate 3, duplicate-name race (20 concurrent POSTs of one name; full table in `docs/notes/duplicate-name-race.md`):

    | Code | Window | 500s |
    |---|---|---|
    | Before (check, then insert) | natural, warm, 20 × 20 | 1 of 400 |
    | Before | widened 200 ms, 10 × 20 | 90 of 200 (10/10 runs) |
    | After (constraint only) | widened and natural | 0 |

    The database never held more than one row per name; the bug was a 500 instead of a 409.
- **Step 8, done.** Seam check: since the in-memory version, only `config.py`, `dependencies.py`, `main.py` and the repositories changed for the port. Route changes were edge validation (UUID types, 409 handling).
- **Step 9, done** (commit `0e4ef7e`). Tests run against `corpusly_test` with the real pool, SQL and commits; the `dependency_overrides` are gone.
  - `DATABASE_URL` set in `os.environ` at the top of `tests/conftest.py`, before `corpusly.config` is imported (the env var beats `.env`).
  - Session `client` uses `with TestClient(app)`, so lifespan opens one pool for the run.
  - Session fixture `test_database`: aborts the run (`pytest.exit`) unless `current_database()` is `corpusly_test`, then loads `db/schema.sql`.
  - Autouse `clean_tables`: `TRUNCATE documents, workspaces;` **before** each test, so a crashed test can't leak rows and the last test's rows stay for inspection. Truncate rather than rollback-per-test, because the app commits inside `get_db_connection`.
  - Result: 2 passed, twice in a row.
  - Hit along the way: an undeclared `DATABASE_TEST_URL` key in `.env` crashed `Settings` (pydantic-settings forbids extra keys by default). Removed from `.env`.
  - Break checks (no truncate; URL pointed at `corpusly`) were reported done; results not recorded here.
- **Step 10, partly done.** Gate 3 breaks:
  - **Duplicate-name race:** done (Step 7).
  - **SQL injection** (f-string in `WorkspaceRepository.create`, throwaway branch): payload `x'); DROP TABLE documents; --` → **500, `documents` still there**. The `DROP` did run: the `--` commented out `RETURNING`, `fetchone()` read the DROP's empty result and raised, and the exception made `get_db_connection` roll back (DDL is transactional). The table survived by luck: a payload ending in a `SELECT` shaped like a workspace would return 200, commit, and drop the table for good. The "after" run on `main` (`%s` parameters) and Break 2 (cross-tenant name leak via a custom `RETURNING`) were not recorded.
  - **Skipped (time):** pool vs connection-per-request latency; sync DB call inside `async def`.

### Stage 4: SQLAlchemy 2.0 + Alembic + N+1 + indexes (2026-11-03 → 2026-12-01)
- **Step 1, done** (`4fe5e62`). Sync `create_engine` (not async): routes are `def`, the limit is DB connections, and async would hide lazy loads behind `MissingGreenlet` instead of teaching them. URL scheme `postgresql+psycopg://`. `pool_size=4, max_overflow=6` (max 10). Lifespan checks one connection at startup and calls `engine.dispose()` on shutdown. `get_session` = `with SessionMaker.begin() as session: yield session` (commit on clean exit, rollback on exception), `scope="function"` so the commit runs before the response is sent.
- **Step 2, done** (`7216deb`). ORM models `Workspaces` / `Documents`; Pydantic schemas moved from `corpusly/models` to `corpusly/schemas`. Issues found in review: `server_default` must be SQL (`func.gen_random_uuid()`), `__tablename__` not `__table__`, trailing commas silently dropping columns, SQLAlchemy `Enum` stores member **names** unless `values_callable` is set, `back_populates` must name the other side's attribute (`configure_mappers()` surfaces errors import doesn't), `onupdate` is ORM-side only.
- **Steps 3–5, done** (`9b42161`, `4d31511`). Alembic: `env.py` takes the URL from `settings` and imports `corpusly.models` so `Base.metadata` is populated. Baseline autogenerated against an **empty** DB (against the existing one it produced an empty migration), reviewed by hand, existing `corpusly` stamped at head; `alembic check` → no drift. Round trip upgrade → downgrade → upgrade exposed a real bug: `drop_table` doesn't drop the enum type, so the second upgrade failed with `DuplicateObject` (42710). Fixed with `DROP TYPE` in `downgrade`. Step 5 breaks skipped.
- **Step 6, done.** `expire_on_commit` kept at the default. Verified order: route returns → response serialized → dependency exit (COMMIT) → response sent. Rule: ORM objects never leave repositories, otherwise serialization could trigger silent lazy loads.
- **Steps 7–8, done** (`39c21ad`). Both repositories on the Session.
  - `create`: `add` + `flush()` inside the `try`. Without the flush, the INSERT is only sent at commit, in `get_session`, outside the `try` → 500 instead of 409; the flush also brings back server-generated id and timestamps via `RETURNING`.
  - SQLAlchemy wraps driver errors: catch `IntegrityError`, map to `WorkspaceNameTaken` only when `exc.orig` is `UniqueViolation`, re-raise anything else.
  - Tenant scoping stays in the `WHERE` (`select(Documents).where(workspace_id, document_id)`); an earlier draft filtered in Python with `is not`, which made every document 404.
  - PATCH: one `UPDATE … COALESCE … RETURNING Documents`. `status` must be bound with the column's enum type (`literal(status, Documents.document_status.type)`); as a plain `str` it's sent `::VARCHAR` and Postgres refuses `COALESCE(varchar, enum)`.
  - `get_by_name` removed (unused).
  - Race re-run after the port (`docs/notes/duplicate-name-race.md`): natural and widened 200 ms, 10 × 20 each → **0 × 500**. Echo: duplicate POST ends in `ROLLBACK` → 409.
- **Step 9, done** (`af61667`). Tests build the schema with Alembic: session fixture guards `current_database()`, runs `DROP SCHEMA public CASCADE; CREATE SCHEMA public` and commits, **then** `command.upgrade(cfg, "head")`. Running the upgrade inside the drop's transaction hangs: Alembic opens its own connection, which waits on the uncommitted drop's lock (reproduced with a lock timeout: `LockNotAvailable`). Why Alembic over `create_all`: `create_all` tests the models, not the migrations production runs. A migration missing a constraint would pass `create_all`-built tests while production is broken. `db/schema.sql` deleted. The constraint-removal break was skipped; there is still no duplicate-name test.
- **Step 10–11, done** (`831a210`). `GET /workspaces/?limit&offset`: workspaces with their documents (`WorkspaceWithDocuments`); lists every tenant until the auth stage; empty page → 200 `[]`. `scripts/seed.py`: 1,000 workspaces × 20 documents, re-runnable, guarded to the `corpusly` DB.
- **Steps 12–13, done** (`3579e13`). N+1:
  - Before: 1 + N lazy loads → **101 queries** per request at `limit=100`. Each lazy load was also a seq scan of all 20,000 documents (no FK index).
  - After: `selectinload` → **2 queries** (`WHERE workspace_id IN (…)`). `joinedload` rejected for a collection: SQLAlchemy wraps the `LIMIT` in a subquery (so pagination stays correct) and requires `.unique()`, but repeats workspace columns on ~2,000 joined rows.
  - Document order within a workspace: relationship `order_by` `created_at, document_id` (meaningful column first, unique tiebreaker last); without it the order is undefined.
  - Both relationships `lazy="raise"`. Break: removing `selectinload` → **500** `'Workspaces.documents' is not available due to lazy='raise'` instead of a silent 101 queries.
  - Latency (`scripts/measure_list.py`): too noisy on a loaded machine (local p50 142–388 ms for the same code); a clean before/after p95 was skipped. Query count is the recorded result.
- **Step 14, done** (`3564b06`). Index `ix_documents_workspace_id_created_at` on `documents(workspace_id, created_at)`; Postgres doesn't index FKs. `list_for_workspace`: Seq Scan, 455 buffers, **2.5 ms** → Bitmap Index Scan, 3 buffers, **0.12 ms**. The `Sort` node remains (index lacks `document_id`; 20 rows per workspace makes the sort trivial). Migration autogenerated, reviewed, round-tripped. Full write-up: `docs/notes/documents-index.md`. Break skipped.
- `corpusly_migrations` was a scratch DB for the empty-DB baseline and downgrade round trips. Now redundant for "does upgrade from empty work" (the test DB does that every run); kept only for trying risky downgrades. Autogenerate against `corpusly` from here on.

### Stage 5: Transactions & concurrency, the credit ledger (2026-12-03 → 2026-12-09)
Full write-up with every number: `docs/notes/credit-ledger-concurrency.md`.
- **Steps 1–4, done** (`a003696`, `e43cfdd`).
  - **Table:** `ledger_entries` (migration `b17f27db145c`).
    - `amount BIGINT` signed, plus an `entry_type` enum.
    - `CHECK` that the sign matches the type.
    - FK `ON DELETE RESTRICT` with `passive_deletes="all"`; `lazy="raise"` both ways.
    - Index on `workspace_id`.
    - The downgrade drops the enum type.
  - **Balance:** `COALESCE(SUM(amount), 0)` cast with `int()`, because `SUM(bigint)` is `numeric` and loads as `Decimal`.
  - **Endpoints:** `GET /balance`, `POST /credits`, `POST /debits`.
    - Unknown workspace → 404; amount ≤ 0 → 422.
    - Insufficient funds → `InsufficientFunds` → **409**: the request is valid, it conflicts with the current state. Not 402, which the spec reserves.
  - **Review bugs:**
    - a `where(Workspaces.workspace_id …)` cross join that summed every tenant's entries;
    - `scalars` vs `scalar`;
    - a `UUID` passed into a `str` schema field.
- **Steps 5, break, done** (`dcc60a0`). `scripts/race_debits.py` and `scripts/serve_widened.py`. Naive debit, correct = 10 successes:
  - natural, 10 × 50: **12–18** successes, **10/10 runs negative**;
  - widened 200 ms, 10 × 40: 13–18 successes, 10/10 negative.
- **Found: threadpool/pool deadlock.**
  - 40 anyio threads + 10 connections. At ≥ 50 concurrent requests, the requests holding connections can't get a thread to run `get_session`'s COMMIT, so everything stalls until the 30 s `pool_timeout` → `QueuePool` 500s.
  - Widened: 40 → 0, 45 → 0, 50 → ~30 per run (92 s).
  - Lock, natural, 50 concurrent: 93 timeouts.
  - All measurements therefore use 40 concurrent requests.
- **Step 6, row lock, done** (`064e663`). `SELECT … FROM workspaces … FOR UPDATE`, then read the balance. Results, 10 × 40, 0/10 wrong:
  - natural: p50 102 ms, p95 148 ms;
  - widened: p95 8.0 s (serialised);
  - 40 different workspaces: no waiting.
- **Step 7, SERIALIZABLE + retry, done** (`e8863cb`, later removed).
  - Built as its own transaction outside session-per-request, with a 40001 retry, full-jitter backoff and a 503 when attempts run out.
  - No backoff: 152 retries per 120 debits, 2–15 × 503.
  - With backoff: 159 retries, 0 failures, p95 158 ms.
  - **72 false aborts** with 40 *different* workspaces (page-level predicate locks).
  - The 10-run measurement was skipped; only 3-run checks.
- **Step 8, decision, done** (`064e663`). Kept the lock: one known contested row, no wasted retries, no false aborts, a one-line change.
  - Costs accepted: same-workspace debits are serialised and each waiter holds a connection; every writer must take the lock.
  - Lock ordering only matters once two rows are locked (e.g. a future transfer).
- **Step 9, idempotency, done** (`1a63ab8`, migration `703ec934c52c`).
  - The `Idempotency-Key` header is required (missing or empty → 422).
  - `UNIQUE (idempotency_key, workspace_id)`, plus a `CHECK` that debits have a key.
  - Same key and amount → 200 with the original entry; different amount → 422.
  - The lookup goes **after** the lock and before the balance check.
  - The migration backfills `legacy-<entry_id>` before adding the `CHECK`. Without the backfill: `check constraint … is violated by some row`. Autogenerate missed the `CHECK`, so it was added by hand.
  - **Gate 3**, 10 × 40 retries of one key:
    - lookup after lock: 40 × 200, 1 entry per run;
    - lookup before lock: 24 × 500 (`UniqueViolation`), still 1 entry per run.
  - Tests: 19 pass. Mutation-checked: the sign bug and the dropped workspace filter are both caught.
- **Step 10, write-up, done.** Note, this log, README checkbox, `CLAUDE.md` stage.

### Stage 6: Auth & multi-tenancy (2026-12-09 → 2026-12-14)
JWT and RBAC by hand: members with `owner` / `editor` / `viewer` roles, every route behind auth, tenant isolation proven by tests. Closes the "anyone can grant credits" gap and the `GET /workspaces/` list that shows every tenant.
- **Step 1, tables (`c089dd7`).** `users` (uuid PK, unique email) and `members` as the user↔workspace many-to-many with a role; composite PK `(user_id, workspace_id)`, no extra index (decided).
- **Step 2, passwords (`9a6c60f`).** Argon2id via `argon2-cffi` (memory-hard; ~38 ms per hash at the defaults), random salt per hash embedded in the string. A corrupt stored hash returns False and logs an error without the password or hash. Fixed: Alembic's `fileConfig` was disabling app loggers.
- **Step 3, signup / login.**
  - Email normalised (strip + lowercase) in the repository, backed by `CHECK (email = lower(email))` (migration `6cff223f8089`, written by hand: autogenerate missed it again).
  - Signup: password 8–128 chars; duplicate email in any case → 409 (`EmailTaken` from the `UniqueViolation`). Responses are typed as the public `UserSchema`; the hash never leaves the server.
  - Login: unknown email and wrong password give the same 401 and message.
  - **Gate 3, timing leak**, 30 logins each, local server:
    - before: unknown email 2.4 ms, wrong password 42.8 ms (median). The unknown-email branch skipped Argon2, so timing revealed which emails have accounts.
    - after (verify against a `DUMMY_HASH` when the user is missing): 35.3–43.7 ms vs 35.0–35.6 ms over 3 runs.
  - Tests: 38 pass. Mutation-checked: no lowercasing, a 404 for an unknown email, an untyped response leaking the hash, and the early return for an unknown email are all caught.
- **Step 4, JWT by hand** (`security/tokens.py`, no library, deliberately). HS256 over `header_b64.payload_b64`; secret in `.env` as `JWT_SECRET`, 15-minute TTL. `decode` order: 3 parts → `alg == "HS256"` (server decides; blocks `alg: none`) → `hmac.compare_digest` on the signature (no byte-by-byte timing) → only then parse the payload and check `exp`. Signs the received bytes, never re-serialised JSON. Raises `InvalidToken`; only decoding errors are converted, real bugs still crash.
  - Tests: 13 (round trip, edited payload, `alg: none`, other secret, expiry boundary, 7 garbage inputs). Mutation-checked: no `alg` check, no `exp` check, `exp` off by one, signing payload only, TTL in days. `==` vs `compare_digest` is not testable by pytest.
  - Later: swap internals for PyJWT behind the same functions; the tests should pass unchanged.
- **Step 5, login returns a token; `get_current_user`.** Login returns `{access_token, token_type: "bearer"}`. `CurrentUser` dependency: Bearer header → decode → `sub` must be a UUID string → user must still exist. Every failure is the same 401 with `WWW-Authenticate: Bearer`. `GET /auth/me` returns the public user.
  - Found while checking: an untyped `/me` returned `hashed_password` to the client; unhandled `InvalidToken` and `payload.sub` gave 500s; a malformed `sub` reached Postgres (`DataError`, 500).
  - A valid signature doesn't mean the account still exists: a deleted user's token is refused by the DB lookup, not by the signature.
  - Tests: 59 pass. Mutation-checked: untyped `/me`, no deleted-user check, malformed `sub` uncaught.
- **Step 6, membership/role dependency.** `MembersRepository.get_role(user_id, workspace_id)` (served by the composite PK). `require_role(minimum)` is a factory: FastAPI turns every plain parameter of a dependency into a request parameter, so a one-function `require_role(minimum, ...)` made `minimum` a query param (shown on a scratch app: a viewer passed `?minimum=viewer` and got into an owner-only route, 200). The closure fixes `minimum` at import. No `members` row → 404 `workspace not found` (same body as an unknown id, same single query); rank below minimum → 403. Aliases `WorkspaceViewer` / `WorkspaceEditor` / `WorkspaceOwner`.
- **Step 7, every route behind auth.**
  - `POST /workspaces/`: the creator becomes `owner` in the same transaction. Found while checking: the owner row was built before the flush, so `workspace_id` was NULL (`NotNullViolation`); the rollback also removed the workspace, which is the point of one transaction (an ownerless workspace would be unreachable).
  - `GET /workspaces/`: joined through `members`, filtered by `user_id` (leading PK column, so indexed). Found while checking: putting `WorkspaceViewer` on it made `workspace_id` a required query param.
  - Documents read = viewer, write = editor; balance = viewer; debits = editor; credits = owner. Route-level `workspace.get` checks removed: the membership 404 covers a missing workspace.
  - Tests: `alice` / `bob` logged-in client fixtures; route × role matrix (8 routes × outsider/viewer/editor/owner). 110 pass. Mutation-checked: credits open to editor, debits open to viewer, add-document open to viewer, unfiltered list, creator not owner.
  - Suite time went from ~4 s to ~16 s: every test now runs Argon2 for signup and login.
- **Steps 9–10, isolation suite and gate 3 breaks.** Two layers guard a document, and each stops a different request. Alice attacking Bob's document `bob-secret`:

  | Code | Alice's ws + Bob's doc | Bob's ws + Bob's doc |
  |---|---|---|
  | both layers | 404 | 404 |
  | no `workspace_id` filter in `DocumentRepository.get` | **200, `bob-secret`** | 404 |
  | no membership check on `GET` document | 404 | **200, `bob-secret`** |

  - Before `tests/test_isolation.py`, each break was caught by one test only, and two breaks (`update` filter, `PATCH` membership) by no cross-tenant test.
  - `tests/test_isolation.py` (6 tests: read and rename via both URL shapes, list, a control). Each of 5 breaks (filter in `get` / `update` / `list_for_workspace`, membership on `GET` / `PATCH`) fails exactly its test. 116 pass.
  - Ledger routes take no child id, so the membership check alone covers them.

- **Step 11, write-up, done.** `docs/notes/auth-multi-tenancy.md`, README checkbox, `CLAUDE.md` stage.

### Stage 7: Redis (2026-12-14 → 2026-12-19)
Plan: 1 measure, 2 choose a cache target, 3 read-through cache, 4 invalidate every write path, 5 break it (stale read, cache-aside race), 6 login rate limit, 7 Redis down, 8 write-up.

- **Step 1, measure, done.** `scripts/measure_requests.py`: SQL per request, p50/p95, DB time split into user lookup / role lookup / route SQL.
  - Auth lookups: about 0.3 + 0.2 ms locally (15–18% of p50); with 1 ms latency per statement about 1.4 + 1.3 ms (36–43%).
  - `GET /balance` SUM: 3.1 ms at 10k ledger entries, 7.7 ms at 100k, 81 ms at 1M (request p50 89.5, p95 101.8 ms). The only cost that grows.
- **Step 2, choose, done.** Cache the balance read only.
  - Not auth lookups: they save about 0.5 ms (Redis has a round trip too), and a cached user/role keeps a deleted user or removed member in for the TTL.
  - Debit never reads the cache: it checks funds with a fresh SUM under the workspace lock. A cached balance would let two debits pass on the same stale value (negative balance).
- **Step 3, read-through cache, done.** `cache/balance.py` `CachedBalance` wraps `LedgerRepository` (not inside it: `debit` calls `get_balance`). Key `balance:{workspace_id}`, TTL 60 s. Module-level client in `redis_client.py`, ping/close in `lifespan`. Tests use Redis db 15, flushed per test, guarded like the DB.
  - `GET /balance` hits: p50 6.27 → 2.96 ms at 10k entries, **89.5 → 2.75 ms at 1M**; 3 → 2 statements. A miss still pays the full SUM.
  - Before invalidation, `test_debit_more_than_balance_is_refused_and_writes_nothing` failed: balance 50 after a debit to 0 (stale read).
- **Step 4, invalidation, done.** `grant` and `debit` record the key on `session.info` (`invalidate_on_commit`); `get_session` deletes after its `with` block, i.e. only after a successful commit. Before the commit, a reader could cache the pre-write value; a second `yield` dependency would also run before the commit (teardown is in reverse order).
  - Found while checking: circular import (repository ↔ cache, fixed with `cache/keys.py`), the session not passed to the cleanup, `delete(None)` / `delete(set)` DataErrors.
  - `tests/test_balance_cache.py` (5 tests), mutation-checked: no grant/debit invalidation, no cleanup, and debit reading a planted cached balance each fail their test. 121 pass.
- **Step 5, break it, done.** `scripts/race_balance_cache.py`: cache-aside race with delete-after-commit.
  - Forced (reader paused between SUM and SET, debit commits in the gap): the cache holds 600 vs real 570; stale for 60.1 s (TTL 60), 5.1 s (TTL 5), forever without a TTL.
  - Unforced, 500 rounds of reader + debit started together: 0–1 stale at 0 ms SUM-to-SET gap, 56 (11%) at 1 ms, 500 (100%) at 5 ms.
  - Decision: keep the TTL as the bound (display-only value). A version counter + `WATCH`/`MULTI` (optimistic) would close it; a distributed lock would make reads wait on writes.
- **Step 6, login rate limit, done.** `security/rate_limit.py`: failed logins per normalised email (10) and per IP (50), fixed 15-minute window, `INCR` + `EXPIRE NX` in one pipeline. Checked before the user lookup and Argon2; unknown emails counted the same (no enumeration via 429); success resets the email counter only.
  - Real server, one IP: real and unknown email both `401 ×10` then `429` (`Retry-After: 900`); correct password while blocked 429; spray trips at the 51st failure. 429 costs 2.5 ms vs 39.9 ms for a 401.
  - Found while checking: increment inside `retry_after` (every login counted, no expiry), `str > int`, `>` for `>=`, non-blocking key's TTL in `Retry-After`, `Retry-After: -2` when a key expires between GET and TTL.
  - `tests/test_login_rate_limit.py` (9 tests), each of 8 bugs fails a test (`min` for `max` was missed until a `Retry-After` test was added).
- **Step 7, Redis down, done.** Before: startup refused; balance and login 500; debit and credits committed then 500 (a retried credit granted twice, SUM 120 → 170). After: every Redis call fails open on `RedisError` with a warning; balance from SUM, writes 200, login unlimited, startup warns.
  - A failing call took 3.7 s (refused) / 7.5 s (unreachable) with 0.25 s timeouts because of redis-py's default 3 retries; with `retries=0`, 0.002 s / 0.25 s. `tests/test_redis_down.py` 132 s → 1.4 s.
  - Redis restarted under the running app: cache and limit resume. 135 pass.
- **Step 8, write-up, done.** `docs/notes/redis.md`, README checkbox, `CLAUDE.md` stage.

### Stage 8: Queues, async ingestion (2026-12-19 → 2026-12-24)
Plan: 1 feel the problem (sync ingestion under load), 2 data model, 3 queue, 4 claim + status machine, 5 idempotency, 6 retries and failures, 7 break: worker crash mid-ingest, 8 break: enqueue lost after commit, 9 write-up.

- **Step 1, sync ingestion under load, done.** `ingestion.py` (500-char chunks, 0.2 s simulated embedding per chunk) inside `POST /documents`; `scripts/load_sync_ingest.py` (N concurrent 10 s uploads, a `GET /auth/me` every 100 ms).
  - N=5: `/auth/me` unaffected. N=10: p50 52.6 s, 49 of 99 got 500 (`QueuePool … timeout 30`), `/health` stopped answering, recovered ~50 s after the uploads. N=15: 786 × 500, never recovered, needed `kill -9`.
  - Cause: the stage 5 threadpool/pool deadlock. Requests holding connections need a thread for their next step; all 40 threads are probes waiting for a connection. Only the 30 s pool timeout breaks it.
- **Step 2, data model, done.** One migration `9e84a7c2307d`: `documents.content`, `UNIQUE (workspace_id, document_id)` on documents, `chunks` with `UNIQUE (document_id, chunk_index)`, composite FK `(workspace_id, document_id)` → documents `ON DELETE CASCADE`, `CHECK (chunk_index >= 0)`. Content not returned by the API.
  - Gate 3 in psql: a chunk with another workspace's id → `violates foreign key constraint "fk_chunks_workspace_id_document_id_documents"`; duplicate `(document_id, chunk_index)` → unique violation; `chunk_index = -1` → check violation.
- **Step 3, queue, done.** Celery, broker Redis (`CELERY_BROKER_URL`, db 1 since step 7; tests use `memory://`). Messages carry ids only. `after_commit(session, action)` replaces `invalidate_on_commit`: cache deletes and enqueues both run after `get_session`'s commit. `POST /documents` returns 202 `pending`.
  - End to end: 202 in 138 ms, `ready` after 10.6 s, 50 chunks. Same load script: N=15 → `/auth/me` p50 23 ms, 0 errors, all ingested after 21.1 s; N=40 → p50 25 ms, 0 errors, 41.4 s (11 worker processes).
  - Found: deleting a workspace mid-ingest → 11 in-flight tasks `ForeignKeyViolation` (handled in step 6).
- **Step 4, claim, done.** `claim()` = `UPDATE … SET processing WHERE … AND status = 'pending'`, rowcount 1 wins. Worker: transaction 1 claim + read content → ingest with no connection → transaction 2 chunks + `ready`. One transaction would make a second worker wait 10 s, hide `processing` from pollers, and hold a connection idle for 10 s per task (max_connections 100 shared).
  - `tests/test_ingestion.py` (8 tests), each of 4 bugs fails its test (no status condition, no workspace scope, claim result ignored, ingest inside the transaction).
- **Step 5, idempotency, mostly done by step 4:** a second delivery can't claim; transaction 2 writes chunks and `ready` together. The reclaim-after-crash case comes with step 7.
- **Step 6, retries and failures, done.** `TransientIngestError` / `PermanentIngestError` (simulated by content starting `FAIL_TRANSIENT` / `FAIL_PERMANENT`; goes away with the real embedding API). Transient: `release` (`processing → pending`), then `self.retry`, backoff `min(2^n, 60) × uniform(0.5, 1.5)`, 5 retries, then `failed` with "gave up after 6 attempts". Permanent: `failed` at once. `documents.error` column (migration `2254e51165f3`), shown in the API, cleared on `ready`. `failed` only appears when it is final.
  - Real worker, 3 documents: permanent → `failed` at 0.1 s; normal → `ready` at 0.7 s; transient → retries in 1.0, 2.0, 5.7, 11.0, 22.6 s → `failed` at 42.5 s.
  - 7 bugs put back, each caught (no release before retry, permanent retried, transient fails at once, `>` vs `>=`, no jitter, no cap, deleted document).
- **Step 7, worker killed mid-ingest, done.** Before: default early ack, `kill -9` the worker 5 s into a 10 s ingest → document `processing` forever (161 s and counting), restarted worker received 0 tasks.
  - Fix: lease + fencing token. `claim()` also takes `processing` rows with `claimed_at < now() - lease`, sets a new `claim_token`, returns it (migration `fd03d6260961`). `mark_ready` / `release` / `fail` require the token, so a worker that lost its lease writes nothing; transaction 3 runs `mark_ready` first and stops on 0 rows. Celery `acks_late=True`, `reject_on_worker_lost=True`, Redis `visibility_timeout` (300 s) > lease (60 s) and > max backoff (90 s). A claim that finds a live lease schedules a check for when it expires (a new message, so the retry budget isn't used).
  - After (lease 20 s, visibility 60 s): whole worker killed → redelivered, reclaimed at 98 s, `ready` at 107 s. Only the pool child killed → requeued at once, "leased by another worker, checking again in 15 s", reclaimed at 21 s, `ready` at 32 s.
  - Found: the broker was on Redis db 0, shared with the cache and rate limits (earlier queue-length checks read db 1 and meant nothing). Moved to db 1; `.env.example` now lists `JWT_SECRET`, `REDIS_URL`, `CELERY_BROKER_URL`.
- **Step 8, enqueue lost after commit, done.** Before (server's broker on a dead port, a healthy worker on the real one): `POST` → **500 in 705 ms** (`kombu.exceptions.OperationalError`, not a `RedisError`, raised in `get_session`'s teardown) with the row committed; the client's retry → 500 and a **second document**; both `pending` after 2 min, worker received 0 tasks.
  - Fix: the `pending` row is the outbox. Publish fails fast (`retry_policy={"max_retries": 0}`: 27 ms then 1 ms; the default policy took 638 ms; `retry=False` took **6,060 ms**); `cleanup_post_commit` also catches the broker error → 202. `sweep_pending` on `celery beat` every 60 s (`expires` = interval): one `UPDATE … SET updated_at = now() … RETURNING` over the oldest `pending` rows older than 5 min (`FOR UPDATE SKIP LOCKED`, batch 100, across all workspaces), commit, then publish. Touching `updated_at` means each document is re-sent at most once per threshold, not once per sweep. Partial index `ix_documents_pending_updated_at` (migration `0734cc8aa6a8`), used by the sweep's plan.
  - After (threshold 20 s, sweep 10 s, run on `corpusly_test`): `POST` with the broker down → **202 in 110 / 9 ms**; worker + beat started → both documents swept once and `ready` 39 s after upload, 50 chunks each.
  - `tests/test_sweeper.py` (8 tests), 7 bugs put back, each caught; "subquery ignores status" first survived (the outer `UPDATE` re-checks) but lets old finished rows use up the batch, so it got its own test.
  - Found: the dev DB's 4,939 seeded `pending` documents (empty content) would be swept and turned `ready` by beat on dev; the after run used `corpusly_test`.
- **Step 9, write-up, done.** `docs/notes/queues.md`; README checkbox; `CLAUDE.md` current stage set to **Testing.**

## Deferred: testing (stage 9)
Skipped on 2026-12-25 at step 1 (coverage audit with `pytest-cov` chosen, not run). Plan kept for later: 1 audit (coverage, gaps), 2 speed (`--durations`, test Argon2 cost), 3 isolation (truncate vs rolled-back transaction; rows left behind by the last test), 4 break: order dependence, 5 flakiness (timing asserts like `< 5` s), 6 fill recorded gaps, 7 fixtures/factories, 8 write-up. Unanswered: what does a covered line prove, and what doesn't it?

### Stage 10: Docker/CI (2026-12-25 → 2026-12-28)
Plan: 1 feel the problem (fresh-clone setup), 2 Dockerfile, 3 docker compose, 4 break (start order, secrets in the image), 5 CI with service containers, 6 break (failing test, missing env), 7 write-up. Runtime: OrbStack.

- **Step 1, done.** Fresh-clone needs: Postgres (role `corpusly`, `corpusly_test` owned by it), Redis (tests flush db 15), uv, `.env` (`DEBUG`, `JWT_SECRET` for tests). Tests run migrations themselves. Hidden: the test URL has no password and passes only because Homebrew's `pg_hba.conf` is `trust` on localhost (a wrong password: 9 passed). `conftest.py` now reads `TEST_DATABASE_URL` / `TEST_REDIS_URL` (defaults unchanged); both guards still refuse the dev DB and Redis db 0.
- **Step 2, done.** `Dockerfile`: `python:3.12-slim`, uv 0.12.1 copied in, deps layer (`--frozen --no-dev --no-install-project`, uv cache mount) before `src/`, second sync installs the project, `app` user (uid 1000) with read-only code, uvicorn as PID 1. 1.96 GB → **418 MB**; rebuild after a unique one-line `src/` change 1.3–1.7 s vs 8.2–9.4 s with copy-everything; a `pyproject.toml` change 3.4 s (cache mount). The cache is keyed on content (a repeated edit was a cache hit). One Docker Hub `502` during a build.
- **Step 3, done.** `compose.yaml`: postgres 17 (volume, `pg_isready`, host port 5433), redis 8 (`redis-cli ping`), `migrate` (one-off `alembic upgrade head`), api (8002, healthcheck), worker, beat (`-s /tmp/celerybeat-schedule`); app services wait for `migrate` to complete and Redis healthy; secrets from `.env` via `${VAR:?}`. Cold start (empty volume) to healthy API **6.5 s**, warm 6.4 s (0 migrations); upload → `ready` in 2.2 s; first beat sweep ran.
  - Found: worker and beat crash-looped (`ModuleNotFoundError: No module named 'packaging'`), and uploads 500'd. `celery` was declared without `[redis]`; kombu needs `packaging` only for its redis extra, and locally `pytest` (dev) supplied it. Fixed with `celery[redis]`.
  - Found: pydantic-settings rejects unknown `.env` keys (`POSTGRES_PASSWORD` → `extra_forbidden`), and its error **printed the value**. Settings now `extra="ignore"`; the exposed local password was regenerated with a fresh volume.
  - Found: one unidentified flaky test (1 failure in 5 full runs). Belongs to the deferred testing stage.
- **Step 4, breaks, done.**
  - Secret in an image: `COPY . .` with a fake `.env`, then `RUN rm .env`. In the container: "No such file". `docker history`: `COPY` 12.3 kB, `rm` 0 B. Unpacked layers: the `COPY` layer still holds `JWT_SECRET=FAKE-…`; the next holds only a whiteout `app/.wh..env`. Deleting later never removes a secret; rotate it. The real `corpusly` image: 0 layers contain a `.env`.
  - Start order: plain `depends_on`, no `migrate`, empty volume. 0.5–1.7 s: `Connection refused` at startup, container exits, restart policy brings it back (1 restart). From 2.9 s: `/health` **200**, `POST /auth/signup` **500**, 72 × `relation "users" does not exist` in 20 s; `compose ps` shows the API simply "Up". It doesn't crash: it reports healthy and fails every real request. `/health` doesn't touch the DB (readiness vs liveness: observability stage).
- **Step 5, CI, done.** `.github/workflows/ci.yml`, on push to `main` and on pull requests, three jobs: `lint` (`ruff check .`), `test` (postgres 17 + redis 8 service containers with healthchecks; `TEST_DATABASE_URL` with a CI-only password; `pytest --durations=10`; `alembic check`), `image` (`docker build` + importing `corpusly.main`, `corpusly.worker`, `kombu.transport.redis` without dev deps). Actions `checkout@v7`, `setup-uv@v10` (uv 0.12.1).
  - Rehearsed locally in a clean copy (no `.env`, no `.venv`) with CI-identical containers: lint clean, 172 passed (23 s), `alembic check` clean, image build + imports OK. Against a password-checking Postgres, today's passwordless URL fails with `fe_sendauth: no password supplied` before any test runs. The `image` job's import step fails on the pre-`celery[redis]` dependencies (`No module named 'packaging'`) though the image builds.
  - The CI passwords aren't GitHub secrets: the databases exist only inside the runner for the run and aren't reachable from outside.
  - On GitHub: first run (`b41fa48`) failed in "Set up job" (`Unable to resolve action astral-sh/setup-uv@v10`): setup-uv has no floating major tag. Both actions now pinned to commit SHAs (`6116f39`). Second run green: lint 7 s, test 58 s, image 22 s.
  - Pushing: git's stored HTTPS token belonged to a different GitHub account (pull-only on this repo). Personal repos now push over SSH via the `github-personal` host alias with a personal key; `~/.gitconfig` sets the personal identity for remotes matching `git@github-personal:*/**` and `user.useConfigOnly = true`.
- **Step 6, CI break, skipped (2026-12-28).** CI runs after a push to `main`, so it only reports; nothing stops a failing commit. Planned and not done: a ruleset on `main` (PR required, `lint`/`test`/`image` required, no force-push or deletion, empty bypass), then a PR with a failing test and one without `JWT_SECRET`, confirming the merge is blocked.
- **Step 7, write-up, done.** `docs/notes/docker-ci.md`; README checkbox and "Running locally"; `CLAUDE.md` current stage set to **Observability.**

### Stage 11: observability (2026-12-28 → 2026-12-29)
- **Step 1, diagnose with today's signals, done (2026-12-28).** Planted fault: the worker's `CELERY_BROKER_URL` pointed at Redis db 2 while the API and beat published to db 1. A document uploaded at 11:39 (202) stayed `pending` for ~5.7 h with nothing reporting it.
  - API log: only `POST …/documents/ 202`; no document id, and a 202 doesn't prove the publish (it still returns 202 on publish failure since stage 8).
  - Worker log: silent apart from the startup banner (`transport: redis://…/2`), the only line that held the cause.
  - Redis db 1: 214 messages waiting, one of them the document; 263 `sweep_pending` tasks by recovery. The outbox sweeper is itself a task on the same queue, so recovery was stuck behind the same fault; the row's `updated_at` never moved.
  - Finding it took four tools (logs, `redis-cli` with the right db and list name, `psql`, the startup banner) and knowledge of the internals; no signal pointed at it. Diagnosis wasn't completed unaided.
  - Fixed by recreating the worker with the normal config: queue drained, document `ready` with 10 chunks.
- User asked to pace the stage faster (2026-12-28).
- **Plan compressed to 5 steps:** 2 logs, 3 readiness + queue health, 4 tracing (small), 5 write-up.
- **Step 2, structured logs, done (2026-12-28).** `corpusly/logs.py`: JSON lines on stdout (stdlib `logging`, no new dependency) with a per-request/per-task context in a `ContextVar`. Middleware writes one `corpusly.access` line per request (method, route template, status, duration_ms, workspace_id, user_id, request_id; uvicorn's access log off); `X-Request-ID` accepted up to 128 chars. Celery: `before_task_publish` adds `request_id` to the message headers, `task_prerun` restores it with task, task_id, workspace_id, document_id; new `ingest queued` and `document ready` lines. Beat-started tasks use their task id.
  - Before: one upload, then search the logs. Document id: 0 worker lines (Celery logs only its own task id). Request id: 0 lines anywhere.
  - After: request id: 4 lines in one search (access 202 62.7 ms → ingest queued → document ready, 10 chunks → task succeeded). Access line ~300 bytes.
  - Break (secrets test): signup logged the user's **Argon2 hash**: SQLAlchemy's `echo` (on with `DEBUG=true`, the local `.env` and test runs) logs query parameters, and its exception messages include them in every environment. Fixed with `hide_parameters=True`. Scan of the rebuilt stack's logs: no password, token, hash or `.env` secret.
  - Tests: 5 in `tests/test_logging.py`; 177 passed. Alembic's `env.py` resets the root level to WARNING during the test schema build, so the test fixture sets INFO itself.
  - Not JSON: Celery's startup banners (printed, not logged).
- **Step 3, readiness and queue health, done (2026-12-29).** `GET /health/ready` (`corpusly/health.py`): **503** if the database is unreachable or its `alembic_version` isn't the code's head; otherwise 200 with `ok`/`degraded` and a `problems` list. Degraded: cache down, broker down, no worker answers a `control.ping` (0.5 s, `limit=1`), or a document pending longer than `pending_stuck_after_seconds` (600 s, two sweep windows). Also reports `pending_documents`, `oldest_pending_seconds`, `queue_waiting` (`LLEN celery` on the broker). `/health` stays liveness. Compose's api healthcheck uses `/health/ready`. Passing health checks are left out of the access log.
  - Cost: p50 3.0 ms, p95 3.7 ms on a healthy stack; 552 ms when no worker answers (the ping waits its timeout).
  - Break 1, step 1's fault replayed (worker on db 2): `degraded`, `workers: 0`, `queue_waiting: 1`, "no worker answered on the broker", 4 s after the upload. Step 1: 5.7 h with no signal.
  - Break 2, stage 10's start order (API on an empty database): `/health` 200, `/health/ready` **503** `unavailable: UndefinedTable`, Docker status `unhealthy`; after `alembic upgrade head`, 200 and `healthy`. Stage 10: "Up", 200 on `/health`, 72 errors in 20 s.
  - Tests: 5 in `tests/test_health.py`, 1 added to `test_logging.py`; 183 passed.
  - Limits: the queue length reads Celery's Redis list by name (`celery`); readiness doesn't say *why* no worker answers.
- **Step 4, tracing, done (2026-12-29).** Viewer: Jaeger 2.23 in compose (UI on 16686; OTLP/HTTP 4318 internal only).
  - Baseline without tracing (40 uploads, 100 lists): upload 202 p50 11.4 / p95 13.5 ms; list 20 documents 3.3 / 5.4 ms; upload → ready 2045 / 2067 ms.
  - Part 1 (packages, Jaeger service, `OTEL_EXPORTER_OTLP_ENDPOINT`) written by the user; OTLP over HTTP, not gRPC (no `grpcio`).
  - Part 2 `tracing.py`: no-op unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set (tests, CI); BatchSpanProcessor; SQLAlchemy on our engine; Redis only on our `redis_client`: global Redis instrumentation also traced kombu's broker traffic, 3 request-less traces in a 5 s idle wait.
  - `greenlet` added: the SQLAlchemy instrumentor always hooks `sqlalchemy.ext.asyncio`, which needs greenlet; SQLAlchemy 2.1 made it optional (2.0 installed it). ~1.1 MB.
  - Part 3: `setup_tracing` also instruments Celery (publish span + `traceparent` in the message headers). API: `FastAPIInstrumentor.instrument_app` with `/health` excluded and ASGI send/receive spans off; `/health/ready` runs under `suppress_instrumentation()` (its SQL/Redis would otherwise be root traces every 2 s). Worker: `setup_tracing` in `worker_process_init` (prefork children; the batch exporter's thread doesn't survive fork).
  - Result: one upload = one trace across both services (22 spans): API request → SELECTs → INSERT → `apply_async/ingest_document` → worker `run/ingest_document` → claim UPDATE → (≈2 s with no spans: chunk + simulated embedding) → UPDATE ready → 10 single-row chunk INSERTs. Stray traces in 60 s: 0 from ~30 health checks; 1 `PING` + 1 `connect` from API startup; 1 `run/sweep_pending` per minute from beat. Image 418 → 442 MB.
  - Jaeger 2.23 removed the old `/api/traces` endpoints; scripts use `/api/v3`.
  - Part 4: `JsonFormatter` adds `trace_id`/`span_id` from the current span (none outside a span or with tracing off). One upload: access line, `ingest queued`, `document ready` and Celery's success line all carry the trace id Jaeger shows; `localhost:16686/trace/<trace_id>` opens it. 184 tests passed.
  - Part 5 (done 2026-12-29):
    - Manual spans: `ingest` in the worker (chars, chunks) and one `embed` per chunk. The upload → ready trace now reads: task 2069 ms = claim 1.6 ms + `ingest` 2009 ms (10 sequential `embed` × 200 ms) + mark ready 1.7 ms + chunk write 3.5 ms. Queue wait ~2–5 ms.
    - Found by the trace: chunks were written one INSERT per chunk. `chunk_id` is generated by Postgres, so the ORM needs `RETURNING` per row and can't batch without a sentinel column. Now one ORM bulk `insert(Chunks)` without RETURNING (the ids are never read). 10 chunks: 10 statements 2.8 ms → 1 statement 2.0 ms; 100: 100 / 16.1 ms → 1 / 8.3 ms; 1000: 1000 / 94.3 ms → 1 / 49.8 ms.
    - Overhead, same build, back to back (40 uploads, 100 lists): upload 202 p50 11.0 ms on vs 10.6 ms off (noise); list 20 documents p50 4.6 vs 2.8 ms, p95 7.0 vs 3.8 ms (~+1.8 ms for ~4 spans); upload → ready 2048 vs 2047 ms. Lever if it matters: sampling via `OTEL_TRACES_SAMPLER`/`_ARG`, no code change.
    - Open: embeds run sequentially (10 × 200 ms); concurrency there is a RAG-stage decision.
Original inputs: Recorded inputs: `/health` is liveness only (it answered 200 while every request failed); one warning per request during a Redis outage; no queue metrics (length, oldest `pending`, failure rate).
- **Step 5, write-up, done.** `docs/notes/observability.md`; README checkbox and run instructions; `CLAUDE.md` current stage set to **Deploy.**

## Paused: deploy (stage 12)
- **Paused 2026-12-30 after step 1/9** (blocked on a payment card for hosting). Resume at step 0 (CI gate) or 2 (where it runs). Load testing (stage 13) is paused too. The AI tracker comes back to both at week 8 (deploy RAG v1) and week 12 (load test). The audit below still applies to that deploy.
- **Plan (2026-12-29):** 0 CI gate on `main` (before continuous deploy), 1 audit, 2 choose where it runs, 3 production config, 4 first deploy (x86 image tagged by SHA in GHCR, migrate, run), 5 continuous deploy, 6 break: bad release + rollback, 7 break: migration the running version can't handle (expand/contract), 8 backups + restore, 9 write-up.
- **Step 1, audit, done (2026-12-30).** Today's `compose.yaml` on a public IP would expose:
  - Jaeger UI `16686`: no login. Routes, SQL text (values hidden by `hide_parameters`), user and workspace ids, timing. Ids alone don't grant access (membership check, 404).
  - Postgres `5433`: strong random password, so brute force isn't the risk; the exposure is: a leaked password works from anywhere, pre-auth bugs, connection-slot exhaustion by unauthenticated connections (100 slots, auth timeout 60 s) locking out the API, constant scanning.
  - API `8002`: plain HTTP, so passwords and bearer tokens readable (and responses modifiable) by anyone on the network path.
  - Fixes: publish only a TLS endpoint (443, plus 80 for redirects/certificates); reach Postgres and Jaeger over an SSH tunnel. Docker's published ports bypass `ufw` on Linux, so not publishing (or binding to `127.0.0.1`) is the fix, not a firewall rule.
Earlier inputs: Recorded inputs: CI doesn't gate `main` (stage 10 step 6); Jaeger stores traces in memory; no metrics or alerting; secrets in env vars visible to `docker inspect`; base images pinned by tag.

## AI phase
Rules, stages and "done when": `docs/ai-phase-plan.md` (imported by `CLAUDE.md`). Calendar and tasks: `docs/ai-phase-tracker.xlsx` (gitignored). The plan maps tracker weeks to stages A1–B3 and lists five places where the plan and the tracker disagree. Tuning experiments go in `docs/experiments.md`.

### Now: A1, LLM call layer (tracker weeks 1–2)
- **Plan (confirmed 2026-12-30; AI phase starts now, tracker start date moved):**
  1. AI-phase rules in `CLAUDE.md`.
  2. Learn: read AI Engineering ch. 1–2 (tokens, sampling, context windows). Pick the provider and model from current docs, with prices and limits checked, not recalled.
  3. LLM client: one interface, timeout, retries with backoff (which errors are retried, which never), provider set by config, one span per call with model, tokens, cost and prompt version.
  4. Document summary as a queue job that reuses the worker's claim, retry and `failed` states.
  5. Ledger charge: reserve before the call, then settle on actual tokens or release on failure. Idempotent per call.
  6. Break: force a timeout and a 429, and kill the worker after the reply but before the ledger write. Expect no double charge and a clear final state.
  7. Structured output: Pydantic-validated; invalid output retried once, then `failed`. Break: a tiny output-token limit cuts the JSON off.
  8. Versioned prompts in the repo; every saved output stores its prompt version and model.
  9. (Should) Stream over SSE. Break: the client disconnects mid-stream, so the upstream call is cancelled and we decide who pays for the half answer.
  10. (Should) Zero-shot vs few-shot vs step-by-step on 10 documents, as a short table.
  11. Stage review (the plan's five questions) and write-up `docs/notes/llm-client.md`.
- **Done when:** every call has a cost, a trace and a prompt version.
- **Step 2, in progress (2027-01-01).** Worked out: why reserve (check-then-charge around a slow LLM call is the stage 5 lookup-before-lock race, and a row lock can't be held through external I/O); hold size N = counted input tokens × input price + `max_tokens` × output price, an upper bound, refunded at settle. Provider must offer: usage per call (also when streaming), published per-token prices, an output cap, a way to count input tokens before sending. Next: read ch. 1–2, choose the provider.
- **Step 1, done (2026-12-30).** `docs/ai-phase-plan.md` added and imported in `CLAUDE.md`, the current stage set to A1, the README checklist rewritten for the AI phase, `docs/experiments.md` started.

## Open items
- **Stage 5 gaps:**
  - The SERIALIZABLE 10-run measurement was skipped (3-run checks only).
  - Unanswered question: `Field(gt=0)` on the amount vs the manual `<= 0` check. What changes in the 422 body?
  - Unanswered question: why lookup-before-lock gave only 0–5 × 500 per run, not ~39.
  - The threadpool/pool deadlock at ≥ 50 concurrent requests is unfixed; deferred to the load-testing stage.
  - `POST /credits` has no auth: anyone can grant. Fixed in the next stage.
- **Stage 6 gaps:** `JWT_SECRET` must be set wherever the app or tests run (CI later). Swagger's Authorize button won't work: `OAuth2PasswordBearer` sends form fields, login takes JSON. Workspace names are UNIQUE across all tenants, so `POST /workspaces/` 409 tells one tenant another's name exists (per-owner uniqueness or none needs a migration; undecided). Cheaper Argon2 parameters in tests would cut the suite time. Signup's 409 reveals that an email has an account (accepted until there is email verification). Unanswered: which queries hit `members` by `workspace_id` alone?
- **Stage 7 gaps:** `scripts/race_debits.py` and `scripts/measure_list.py` send no token, so they now get 401 (need signup/login like `measure_requests.py`). `REDIS_URL` must be set wherever the app runs (CI later). Credits has no idempotency key (a retry after any post-commit failure double-grants). One warning per request during a Redis outage (log sampling: observability stage). `request.client.host` behind a proxy (deploy stage). Cache-aside race bounded by the 60 s TTL, not closed (version check + `WATCH`/`MULTI` documented).
- **Stage 11 gaps:** no metrics (Prometheus dropped from the compressed plan) and no alerting; readiness says *that* no worker answers, not why; queue length reads the `celery` list by name; per-request Redis-outage warning still unthrottled; Jaeger in-memory only; embeds sequential (RAG stage).
- **Stage 10 gaps:** CI doesn't gate `main` (step 6 skipped: ruleset + blocked-PR break). One unidentified flaky test (1 in 5 runs). `extra="ignore"` hides typos in optional settings. Base images pinned by tag, not digest. uv stays in the runtime image.
- **Stage 8 gaps:** `POST /documents` has no `Idempotency-Key` (a dropped connection after commit still duplicates on retry). Fault injection (`FAIL_TRANSIENT` / `FAIL_PERMANENT` content) lives in production code: gate it behind a setting or remove it with the real embedding API. Fixed 60 s lease (a heartbeat if documents get slower). Recovery after a whole machine dies takes 5+ min (visibility timeout). No queue metrics (observability stage). Dev DB seed: 4,939 `pending` rows would be swept by beat on dev; 5,013 seeded `processing` rows have `claimed_at` NULL and are never reclaimed. Redis persistence not configured. `scripts/load_sync_ingest.py` name is out of date. Celery's `worker_cancel_long_running_tasks_on_connection_loss` default changes in 6.0.
- Dev DB has leftover `race-debit-*` workspaces and their ledger entries (cleanup SQL in the `scripts/race_debits.py` docstring), and `timing-*@example.com` / `probe-*@example.com` users and `probe-*` workspaces from manual auth checks.
- **Stage 4 gate gaps:** no duplicate-name (409) test; no test for `GET /workspaces/` (`lazy="raise"` only protects tested paths); N+1 has no clean p95 before/after; index and Alembic constraint-removal breaks skipped.
- Branch `break/sqling` (SQL injection f-string) still exists; delete it with `git branch -D break/sqling`. Also `experiment/event-loop`.
- Timezone: the session timezone is `Asia/Kolkata`, so API timestamps show `+05:30`. Option: `ALTER ROLE corpusly SET timezone = 'UTC'`. Undecided.
- `database.py`: one-line justification for `pool_size=4, max_overflow=6`.
- `pyproject.toml`: `psycopg[binary,pool]` → drop `[pool]` (psycopg_pool is no longer used).
- Optional: schema ids as `UUID` instead of `str`; ORM attribute `document_status` vs API `status`; plural model class names.
- `POST /workspaces` returns 200 (not 201) and 307s without the trailing slash; `WorkspaceReponse` typo.
- Running `pytest` outside the repo root fails (`.env` and `alembic.ini` are cwd-relative). Accepted: run from the root.
- Dev DB has leftover `race-*` / `echo-*` workspaces from manual testing.
- The three check questions in `docs/notes/connections-pools-transactions.md` are unanswered.
- Repo is public; `CLAUDE.md` and `docs/week-02-review.md` are tracked. Decide on visibility.
- Commits must use `Chirayu Jhakal <jhakalchirayu@gmail.com>`. Never use the work account.

## Run
```sh
brew services start postgresql@17
uv run alembic upgrade head          # dev DB to the latest migration
uv run python scripts/seed.py        # optional: 1,000 workspaces x 20 documents
uv run uvicorn corpusly.main:app --reload
uv run pytest -q                     # from the repo root; rebuilds corpusly_test with Alembic
```
