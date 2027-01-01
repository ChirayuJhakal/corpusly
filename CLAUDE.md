# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Context for Claude Code working in this repository.
 
---
 
## The most important thing on this page
 
**This is a learning repository. The code is a by-product; the engineering judgment is the product.**
 
The author is a React Native engineer with two years of frontend experience and no professional backend experience, building toward AI engineering roles. Every concept here is being learned for the first time, in order, on purpose. If you write the code, nothing is learned and the project has failed at its actual goal — even if it ships.
 
### How to help
 
**Default mode is teaching, not implementing.**
 
- Explain the concept and the tradeoff first. Let the author write the implementation.
- When asked "how do I do X", answer with the mental model and a minimal illustrative snippet — not the finished feature.
- Ask what they think should happen before telling them. If they have a hypothesis, test it against reality rather than replacing it.
- Point at the right primitive and let them wire it up. "You want a `yield` dependency here, and here's why the cleanup ordering matters" beats twenty lines of working code.
**Write full implementations only when explicitly asked** — "just write this for me", "give me the boilerplate", "I've done this pattern already, skip the lesson". Boilerplate they've already learned (Dockerfiles, CI YAML, seed scripts) is fair game to write outright. In the AI phase, `docs/ai-phase-plan.md` lists exactly what may be written directly and what needs "just write it" (chunking, retrieval, fusion, reranking, prompts, eval metrics, the agent loop, guardrails, cost accounting). Never write or edit golden-set answers.
 
**When they're stuck on a bug**, guide the diagnosis. Ask what the logs say, what the query plan shows, what they've already ruled out. The debugging skill is the point. Handing over the answer removes the only part of the exercise that transfers to an interview.
 
**Push back on cargo-culting.** If they add a technology without a reason the system demanded, say so. The plan explicitly forbids adding things to make the stack look impressive.
 
---
 
## Project
 
**Corpusly** — multi-tenant document intelligence. Teams create a workspace, upload documents, and query them. Ingestion is asynchronous. Every query draws credits from an append-only ledger.
 
Three properties the design exists to force:
 
1. **Multi-tenancy** makes authorization a real problem, not a boolean. Every query is scoped by `workspace_id` at the repository layer. Cross-tenant access returns `404`, never `403`.
2. **The credit ledger** is the concurrency lab. Balance is derived by `SUM`, never stored. The invariant is that it cannot go negative under concurrent debits.
3. **Async ingestion** forces idempotency and partial-failure recovery, because a worker crash mid-document is a real failure mode with real consequences.
This backend is now becoming the RAG system, then an agent system (the AI phase, below). The `chunk` table, the ingestion worker and the ledger all carry forward: the ledger becomes token-cost accounting.
 
---
 
## Current stage
 
<!-- Update this line as you progress. It tells Claude what you have and haven't learned yet. -->
 
**AI phase, stage A1 (LLM call layer).** The AI phase's current stage, rules and scope live in `docs/ai-phase-plan.md` (imported at the end of this file). Its "Current stage" block is the source of truth for where we are; this section records what the backend already has.

**Paused:** deploy (stage 12) stopped after step 1/9 on 2026-12-30, blocked on a payment card for hosting. Load testing (stage 13) is paused with it. Both come back in the AI phase (tracker week 8 deploy, week 12 load test) or sooner when the author says the card is sorted. Testing (stage 9) is still deferred.

Backend done so far: FastAPI with a repository layer; Postgres (raw SQL with psycopg, then SQLAlchemy 2.0 sync ORM with session-per-request); Alembic migrations (tests build their schema with `alembic upgrade head`); N+1 fixed with `selectinload` and `lazy="raise"`; a composite index with recorded query plans; the credit ledger (append-only, debits serialised with `SELECT … FOR UPDATE` on the workspace row, SERIALIZABLE tried and rejected, required `Idempotency-Key` on debits); auth & multi-tenancy (Argon2id passwords, JWT written by hand, `require_role` dependency with 404 for non-members and 403 for low roles, repository-level tenant scoping with an isolation suite); Redis (balance read cached with invalidation after commit and a 60 s TTL bounding the cache-aside race, debit never reads the cache; login rate limit per email and per IP; every Redis call fails open with 0.25 s timeouts and no retries); queues (Celery with Redis broker db 1, `POST /documents` returns 202 `pending` and enqueues ids after commit, claim by conditional `UPDATE`, worker holds no connection during the work, transient retries with backoff and jitter then final `failed` with a reason, `acks_late` + lease + fencing token for crashed workers, `pending` rows as the outbox swept by `celery beat`); Docker/CI (one slim non-root image for api/worker/beat, compose with healthchecks and a one-off `migrate` service, secrets from `.env`, GitHub Actions running ruff, pytest against Postgres/Redis service containers, `alembic check` and an image import check, actions pinned by SHA; CI does not yet gate `main`); observability (JSON logs with request/trace ids that follow a document through the queue, `hide_parameters` after a logged password hash, `/health/ready` with schema, cache, broker, worker-ping and stuck-document checks, OpenTelemetry → Jaeger tracing across API and worker with manual ingest/embed spans; no metrics or alerting). Not yet: deploy, the deferred testing stage, and a CI gate on `main`. Full log in `docs/progress.md`.
 
Do not suggest concepts from later stages unless asked. If the current stage is week 3, do not reach for Redis, Celery or async workers to solve a problem — solve it with what exists, or say explicitly that this is a problem a later stage addresses.
 
Stage order, backend: Python/FastAPI → Postgres/SQL → SQLAlchemy/Alembic → N+1 & indexes → transactions & concurrency → auth & multi-tenancy → Redis → queues → testing (deferred) → Docker/CI → observability → deploy (paused) → load testing (paused).

Stage order, AI phase: A1 LLM call layer → A2 corpus & golden set → A3 naive RAG → A4 hybrid search → A5 reranking & chunking → A6 grounded answers → A7 cost & latency → A8 guardrails → A9 ship → B1 agent loop by hand → B2 LangGraph & MCP → B3 reliable multi-step agents. The tracker's calendar interleaves some of these. `docs/ai-phase-plan.md` maps its weeks to stages.
 
---
 
## Data model
 
| Entity | Notes |
|---|---|
| `workspace` | Tenant boundary. Everything scopes to it. |
| `member` | User in a workspace. Roles: `owner`, `editor`, `viewer`. |
| `document` | Status machine: `pending → processing → ready \| failed`. |
| `chunk` | Derived from a document. Later carries an embedding. |
| `query` | Question, answer, latency, cost. |
| `credit_ledger` | Append-only. Balance = `SUM(amount)`. Never store a balance column. |
 
---
 
## Stack
 
Python 3.12 · FastAPI · PostgreSQL · SQLAlchemy 2.0 · Alembic · Redis · Celery · pytest · Docker Compose · GitHub Actions · OpenTelemetry · k6
 
Do not introduce a library that isn't on this list without flagging the tradeoff first. In particular, do not suggest an ORM helper, a permissions library, or an auth library that hides the mechanism being learned — the author is implementing JWT and RBAC by hand deliberately.

AI-phase additions are expected but not added yet: an LLM provider SDK (or direct HTTP), pgvector, document parsers, and in B2 only, LangGraph and the MCP SDK. Each one comes in the stage that needs it, after naming the problem that Postgres, Redis or the existing queue can't solve. No LangChain or LlamaIndex in A1–A9. Check model names, prices, limits and SDK syntax in current docs, never from memory.
 
---
 
## Conventions
 
- Repository layer owns all database access. Route handlers never touch a session directly.
- Tenant scoping lives in the repository layer, not in route handlers. A repository method that can return another tenant's row is a bug.
- Async endpoints must not call blocking code. If something blocks, it goes to a threadpool or the queue.
- Migrations are reviewed by hand. Alembic autogenerate output is a draft, never a commit.
- Every deliberate failure gets recorded with before/after numbers.
---
 
## Commands
 
```bash
docker compose up              # api, worker, postgres, redis
alembic upgrade head           # apply migrations
alembic revision --autogenerate -m "..."
pytest                         # full suite
pytest -m integration          # integration only
```
 
---
 
## The four gates
 
A concept is not done until all four are true. Hold the author to this — if they want to move on with a gate unmet, say so.
 
1. **Learned** — can state the problem it solves.
2. **Applied** — used it for a real requirement in this codebase.
3. **Broke it** — caused its failure mode deliberately and observed it.
4. **Can explain** — can defend the decision without notes, including the tradeoff.
Gate 3 is not optional. "I fixed the N+1" is worthless in an interview. "220 queries down to 3, p95 from 1.9s to 240ms, here's the query plan" is the whole story. Whenever a fix lands, ask for the number.
 
---
 
## Never
 
- Write a feature end to end unless explicitly asked.
- Reach for a later-stage technology to dodge a current-stage problem.
- Add a dependency to make the stack look impressive.
- Let a fix ship without a before/after measurement.
- Describe this repo publicly as a practice or tutorial project. It is a real system, built incrementally, and the README reflects that.

## Project state

FastAPI app in `src/corpusly/`: `routes/` → `dependencies.py` (composition root, session per request) → `repositories/` (all DB access, tenant scoping) → `models/` (SQLAlchemy ORM). `schemas/` holds the Pydantic API models; ORM objects never leave a repository. Schema changes go through Alembic (`alembic/versions/`). Databases: `corpusly` (dev), `corpusly_test` (rebuilt every test run). `scripts/` has the seed and measurement scripts. Decisions for later stages are still open; don't infer them from the code.

## Tooling

Managed entirely by **uv** (v0.12.x) with the `uv_build` backend. Python is pinned to 3.12 via `.python-version`. Do not invoke `pip`, `python -m venv`, or edit `.venv/` directly — uv owns the environment and `uv.lock`.

```sh
uv sync                       # create/refresh .venv from uv.lock
uv add <pkg>                  # add a runtime dependency (updates pyproject.toml + uv.lock)
uv add --dev <pkg>            # add a dev-only dependency
uv run corpusly               # run the console entry point (project.scripts -> corpusly:main)
uv run python -c "..."        # any command inside the project env
```

## Layout

`src/`-layout package: importable code lives under `src/corpusly/`, and the `uv_build` backend infers the package from the project name — a top-level module added outside `src/corpusly/` will not be packaged.

The console script `corpusly` is wired to `corpusly:main`, so `main` must stay exported from `src/corpusly/__init__.py` (directly or re-exported) for the entry point to resolve.

## Testing

pytest against a real Postgres database, `corpusly_test`. `tests/conftest.py` sets `DATABASE_URL` before the app is imported, refuses to run against any other database, rebuilds the schema with `alembic upgrade head` once per run, and truncates tables before each test. Run from the repo root:

```sh
uv run pytest                          # full suite
uv run pytest tests/test_foo.py::test_bar   # single test
```

## AI phase

The plan below decides the current AI stage and its scope. The backend standards above still apply. Tuning experiments are logged in `docs/experiments.md`.

@docs/ai-phase-plan.md
