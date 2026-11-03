# Progress log

Last updated: 2026-11-03. **Stage 3 (Postgres, raw SQL, psycopg 3) complete.** Next stage: SQLAlchemy 2.0 + Alembic.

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

Out of scope for this stage: SQLAlchemy/Alembic, extra indexes (week 4), Docker Compose (week 10), async driver.

## Next: Stage 4, SQLAlchemy 2.0 + Alembic
Replace the hand-written SQL and `db/schema.sql` with models and hand-reviewed migrations, then compare what the ORM generates against the SQL written by hand in Stage 3.

## Open items
- Branch `break/sqling` (SQL injection f-string) still exists; delete it with `git branch -D break/sqling`. Also `experiment/event-loop`.
- Timezone: the session timezone is `Asia/Kolkata`, so API timestamps show `+05:30`. Option: `ALTER ROLE corpusly SET timezone = 'UTC'`. Undecided.
- `main.py`: re-add a correct one-line justification for the pool sizes.
- `status` aliasing happens in two places (SQL alias and mapper); pick one. Optional: model ids as `UUID` instead of `str`.
- `WorkspaceRepository.get_by_name` is unused.
- `POST /workspaces` returns 200 (not 201) and 307s without the trailing slash; `WorkspaceReponse` typo; ruff import-sort warning (I001) in `models/documents.py`.
- The three check questions in `docs/notes/connections-pools-transactions.md` are unanswered.
- Repo is public; `CLAUDE.md` and `docs/week-02-review.md` are tracked. Decide on visibility.
- Commits must use `Chirayu Jhakal <jhakalchirayu@gmail.com>`. Never use the work account.

## Run
```sh
brew services start postgresql@17
uv run uvicorn corpusly.main:app --reload
uv run pytest -q
```
