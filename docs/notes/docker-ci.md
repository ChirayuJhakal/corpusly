# Docker and CI: one image, one command, a suite that runs on every push

## What this stage closes
Before it, running Corpusly meant a Homebrew Postgres and Redis, a hand-made `.env`, `uv sync`, migrations, and three processes started by hand. Nothing ran the tests except someone remembering to.

Now:
- one image serves the API, the worker and beat;
- `docker compose up` starts the whole system, migrations included, in about 6.5 s;
- GitHub Actions runs lint, the full suite against a real Postgres and Redis, and an image check on every push to `main` and every pull request.

Commits: `920065e` (image, compose, the fixes running them forced), `b41fa48` (CI), `6116f39` (actions pinned by SHA).

## What a fresh clone needed
Listing it exposed one requirement nobody chose:

| Needed | Detail |
|---|---|
| Postgres ≥ 13 | role `corpusly`, and `corpusly_test` **owned** by it (the suite runs `DROP SCHEMA public CASCADE`) |
| Redis | not optional: every test flushes db 15 |
| uv | fetches Python 3.12 from `.python-version` |
| `.env` | tests only need `DEBUG` and `JWT_SECRET`; `conftest.py` sets the rest |
| Migrations | the suite runs them itself; only the dev database needs `alembic upgrade head` |
| Processes | uvicorn, the Celery worker, `celery beat` |

**The hidden one:** `conftest.py` hard-coded `postgresql+psycopg://corpusly@localhost:5432/corpusly_test`, with no password, and the suite passed. Homebrew's `pg_hba.conf` has `host all all 127.0.0.1/32 trust`: localhost connections are never asked for a password. A deliberately wrong password still gave `9 passed`. The official Postgres image and GitHub's service containers use `scram-sha-256` for network connections.

**The fix:** `conftest.py` reads `TEST_DATABASE_URL` and `TEST_REDIS_URL`, with the old local values as defaults. It's a separate name, not `DATABASE_URL`, because the suite drops the schema of whatever it connects to. An environment configured for the app (a shell with `.env`, the API container, later a server) must never hand that URL to the tests. The two guards remain the second layer: `TEST_DATABASE_URL` pointed at the dev database is refused (`refusing to run: tests would wipe database 'corpusly'`, still 20,000 documents), and so is Redis db 0.

## The image
```dockerfile
FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.1 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
COPY README.md alembic.ini ./
COPY alembic/ ./alembic/
COPY src/ ./src/
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev
RUN useradd --create-home --uid 1000 app
USER app
ENV PATH="/app/.venv/bin:$PATH"
CMD ["uvicorn", "corpusly.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

| Choice | Why |
|---|---|
| `slim` base | wheels need no compilers; the full image is mostly build tools |
| uv copied in, pinned | the base image has no uv (`uv: not found` was the first build); the same uv as the laptop resolves `uv.lock` the same way |
| Dependencies before `src/` | a layer rebuilds when its inputs change, and so does every layer after it. Ordered from least to most often changed |
| `--frozen --no-dev` | exact versions from the lock; no pytest or ruff in the runtime image |
| Second `uv sync` after `src/` | installs `corpusly` itself; without it, `ModuleNotFoundError: No module named 'corpusly'` (the `src/` layout isn't on the import path) |
| Cache mount | uv's download cache survives between builds without being in the image |
| `UV_COMPILE_BYTECODE` | the code is read-only at runtime, so Python couldn't cache `.pyc` files and would recompile on every start |
| `UV_PYTHON_DOWNLOADS=0` | use the image's Python, never a downloaded one |
| `app` user, no `chown` | not root inside the container; the app can read its code but not change it (`touch /app/x`: Permission denied) |
| venv on `PATH`, uvicorn as `CMD` | uvicorn is PID 1, so `docker stop`'s `SIGTERM` reaches it directly; no `uv run` wrapper process |
| `0.0.0.0` | inside a container, `127.0.0.1` is only the container |

`.dockerignore` keeps `.env`, `.venv`, `.git` and caches out of the build context; the explicit `COPY` lines keep `tests/`, `docs/` and `scripts/` out of the image.

| | First Dockerfile | Final |
|---|---|---|
| Builds | `uv: not found` | cold build 29 s (including the base image download) |
| Starts | (with uv added) `ModuleNotFoundError` | `/health` 200, login 401 (reached Postgres and Redis) |
| Size | 1.96 GB | **418 MB** |
| Runs as | root, everything in `/` | uid 1000 in `/app`, code read-only |

**Rebuild after a one-line change in `src/`,** with a unique line each run:

| Run | Dependencies layered first | Copy everything, then sync |
|---|---|---|
| 1 | 1.7 s | 8.2 s |
| 2 | 1.3 s | 9.4 s |
| 3 | 1.3 s | 8.6 s |

A `pyproject.toml` change, which rebuilds the dependency layer, took 3.4 s with the cache mount.

Two things distorted the first measurement:
- **The cache is keyed on content, not timestamps.** Appending `# change 1` again recreated a file Docker had seen before, so both orders were instant cache hits.
- **Docker Hub returned a `502 Bad Gateway` once.** BuildKit checks the base image's metadata online, so a registry hiccup can fail an otherwise fully cached build.

## The compose stack

| Service | Role |
|---|---|
| `postgres` | Postgres 17, a named volume, `pg_isready` healthcheck, host port 5433 (5432 is the local Homebrew one) |
| `redis` | Redis 8, `redis-cli ping` healthcheck, not published |
| `migrate` | the image running `alembic upgrade head` once, then exiting |
| `api` | port 8002, healthcheck on `/health` |
| `worker` | `celery … worker` |
| `beat` | `celery … beat -s /tmp/celerybeat-schedule` (the code directory is read-only) |

- **Start order.** App services wait for `migrate` to **complete successfully** and for Redis to be healthy; `migrate` waits for Postgres to be healthy. A plain `depends_on` only waits for a container to *start*.
- **Migrations as their own service,** not in the API's start command. Several API containers would all run them at once (Alembic takes no lock), a failed migration would take down whichever container ran it, and every restart would become a schema change. Now a failed migration means the API never starts.
- **`restart: unless-stopped`** covers what ordering can't: a dependency going away later.
- **Secrets** come from `.env` through `${POSTGRES_PASSWORD:?…}` and `${JWT_SECRET:?…}`. Compose reads `.env` only to fill placeholders, and `:?` fails loudly instead of substituting an empty string. The app containers get their own URLs with `postgres` and `redis` as hostnames.

| | Result |
|---|---|
| Cold start, empty volume → healthy API | **6.5 s**, 10 migrations applied |
| Warm start | 6.4 s, 0 migrations |
| Upload through the stack | 202 in 62 ms → `processing` 0.3 s → `ready` 2.2 s, 10 chunks |
| Beat | first sweep after ~47 s |

## What running it found
- **`celery` was declared without `[redis]`.** The worker and beat crash-looped with `ModuleNotFoundError: No module named 'packaging'` from kombu's Redis transport, and uploads returned 500 while publishing. kombu requires `packaging` only for its `redis` extra. Locally, `pytest` (a dev dependency) installed it, so the gap only showed in an image built `--no-dev`. Fixed with `celery[redis]`.
- **pydantic-settings rejects unknown `.env` keys.** Adding the compose-only `POSTGRES_PASSWORD` broke the app's settings with `extra_forbidden`, and the validation error **printed the password's value**: a configuration mistake can put a secret in a log. Settings now use `extra="ignore"`, so a typo in an *optional* setting is silently ignored, while required ones still fail. The exposed local password was regenerated and its volume recreated.
- **A flaky test:** 1 failure in 5 full runs, not identified. It belongs to the deferred testing stage.

## Breaking it
**A secret "deleted" in a later layer.** A throwaway image with a fake `.env`: `COPY . .`, then `RUN rm .env`.

| Where you look | What you see |
|---|---|
| Inside a container | `cat: /app/.env: No such file or directory` |
| `docker history` | `COPY . .` 12.3 kB; `RUN rm .env` 0 B |
| `docker save`, then unpack the layers | one layer still holds `app/.env` with `JWT_SECRET=FAKE-…`; the next holds only the whiteout `app/.wh..env` |

Layers are read-only and only ever added to; a delete is a marker that hides the file in the merged view. Everything the image is pushed to carries the original layer. A secret that reaches a layer must be **rotated**. Build steps that need a secret use `RUN --mount=type=secret`, which never writes it to a layer. The real image: 0 layers contain a `.env`.

**Start order without health conditions or `migrate`,** on an empty volume:

| Time | API container | `GET /health` | `POST /auth/signup` |
|---|---|---|---|
| 0.5 s | running, 0 restarts | — | — |
| 1.7 s | restarted once (`Connection refused` at startup) | — | — |
| 2.9 s on | running | **200** | **500** |

Once Postgres accepted connections, the startup check (`engine.connect()`) passed, and the API ran with no tables: 72 × `relation "users" does not exist` in 20 s while `/health` kept answering 200 and `compose ps` showed it "Up". A crash gets restarted; an app reporting healthy while failing every request keeps receiving traffic. `/health` checks liveness, not readiness; a readiness check belongs to the observability stage.

## CI
`.github/workflows/ci.yml`, on push to `main` and on pull requests:

| Job | Steps | Why |
|---|---|---|
| `lint` | `uv sync --frozen`, `ruff check .` | fails in seconds on style |
| `test` | Postgres 17 and Redis 8 service containers with healthchecks; `pytest --durations=10`; `alembic check` | the suite against a password-checking database; the slowest tests visible on every run; a model change without a migration fails |
| `image` | `docker build`, then importing `corpusly.main`, `corpusly.worker`, `kombu.transport.redis` inside the image | catches an image that builds but can't run without dev dependencies |

- **CI passwords aren't GitHub secrets.** The service databases exist only inside the runner for the length of the run and can't be reached from outside, so `ci-only-password` and `ci-only-jwt-secret-used-nowhere-else` are in the YAML, named so nobody reuses them.
- **`permissions: contents: read`**, a `concurrency` group that cancels superseded runs, and a timeout on every job.
- **Actions are pinned to commit SHAs** (`checkout` v7.0.1, `setup-uv` v10.4.2). A tag can be moved to point at other code; a SHA can't.

**Rehearsed before pushing,** in a copy of the repo with no `.env` and no `.venv`, against containers configured like the workflow's services:
- the old passwordless URL failed before any test ran: `fe_sendauth: no password supplied`; with the password, 172 passed;
- the `image` job's import step failed on the dependencies from before `celery[redis]` (`No module named 'packaging'`), although that image built fine;
- `ruff check .` found 5 errors in the newest migration, which had never been linted (Alembic's template uses old-style type hints).

**On GitHub:**
- The first run failed in "Set up job" in 2–3 s: `Unable to resolve action astral-sh/setup-uv@v10`. That action publishes only exact version tags, and I'd assumed a floating major tag like `actions/checkout`'s. Pinning by SHA fixed it.
- The second run passed: `lint` 7 s, `test` 58 s (172 passed in 36 s; `alembic check` clean), `image` 22 s. The slowest test is the IP-spray rate-limit test, at 3.4 s (50 logins through Argon2).

**Pushing** needed its own fix. Git's stored HTTPS token belonged to a different GitHub account, with pull-only access to this repo. Personal repositories now push over SSH through a host alias with their own key, and the git identity is chosen from the remote URL.

## Costs and open items
- **CI reports, it doesn't gate.** Commits go straight to `main`, and CI runs afterwards, so a failing commit is already on `main` when it turns red. The break (a ruleset requiring a PR and the three checks, then PRs with a failing test and without `JWT_SECRET`) was planned and skipped. The deploy stage will ship `main`, so this should be closed first.
- **`/health` is liveness only.** It answered 200 while every request failed; readiness belongs to the observability stage.
- **One flaky test**, unidentified, and the suite's ~36 s is mostly Argon2: the deferred testing stage.
- **`extra="ignore"`** trades loud failures for typos in optional settings.
- **Environment variables are visible** to anyone who can run `docker inspect` on the host; production secrets belong in a secrets manager (deploy stage).
- **uv (~40 MB) stays in the runtime image;** a multi-stage build would drop it.
- **Base images are pinned by tag** (`python:3.12-slim`, `postgres:17`, `redis:8`), not by digest, so a rebuild can pick up a new patch release.
- **No Redis persistence** in compose; the outbox sweep recovers lost queue messages (stage 8).
