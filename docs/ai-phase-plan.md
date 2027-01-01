# Corpusly: AI Engineering Phase

Instructions for Claude Code. The backend phase built Corpusly, a multi-tenant document intelligence platform. This phase turns the same codebase into a production RAG system, then adds agents.

**If this conflicts with the backend instructions in `CLAUDE.md`:** this file decides which stage I'm in and what's in scope. The backend engineering standards there still apply.

## Current stage

> **Stage: A1** (A0 deferred, see below)
> **Working on:** A1 step 2: read AI Engineering ch. 1–2, pick the provider and model from current docs. Step plan in `docs/progress.md`.
> **Blocked on / open question:** A0 deploy and load test are blocked on a payment card for hosting.

I update this block. Read it first and stay inside that stage. If I ask for something from a later stage, say which stage it belongs to and ask whether I want to jump ahead.

**A0 deferred (2026-12-30).** I chose to start A1 before A0 is done, which overrides "Don't start A1 before this" below. Deploy stopped after step 1/9 (the exposure audit, in `docs/progress.md`). A0 is still open: deploy comes back at tracker week 8 ("Deploy RAG v1 to a public URL"), or sooner once the card is sorted, and the load test at week 12. Until then, nothing in A1–A8 may depend on a public URL.

## Calendar: the tracker

`docs/ai-phase-tracker.xlsx` (gitignored, a personal copy) holds the 20-week calendar: weekly plan, tasks with Must/Should/Could, reading, the concept gates, the break-fix log and eval runs. This file holds the rules and what "done" means. When they differ, this file wins for scope and rules. The tracker wins for order and dates.

How tracker weeks map to stages:

| Tracker weeks | Tracker stage | Stages here |
|---|---|---|
| 1–2 | LLM calls in Corpusly | A1 |
| 3–4 | Ingestion and vectors | A2 (corpus, golden set), A3 (parse, chunk, embed, pgvector) |
| 5 | Naive RAG with citations | A3 baseline, parts of A6 (citations, "I don't know") |
| 6 | Eval harness and LLM judge | A2 harness, A6 faithfulness, A9 evals in CI |
| 7 | Hybrid search and reranking | A4, A5 reranking, A3 exact-vs-HNSW break |
| 8 | Chunking experiments, deploy, post 1 | A5 chunking, **A0 deploy**, A9 post |
| 9 | Guardrails | A8 |
| 10–11 | Tracing, cost, caching, models, routing | A7 |
| 12 | Load test, real users | **A0 load test**, A9 users |
| 13 | Agent loop by hand | B1 |
| 14–15 | LangGraph, checkpoints, MCP | B2 |
| 16–17 | Triage agent and agent evals | B3 |
| 18–20 | Fine-tuning, write-ups, interviews | Not in the stages here (see conflicts) |

### Where the two disagree (decide before that week)

1. **Golden set and scorer timing.** A2 wants the golden set *and* one command that scores a dummy retriever before any embedding. The tracker writes the questions in week 4 but scripts the eval run in week 6, while week 5 already needs recall@5. Proposal: write the retrieval scorer (recall@k, MRR) in week 4 and leave the LLM judge in week 6.
2. **Self-hosted models (week 11) and LoRA (week 18)** are against "Not now: fine-tuning, self-hosted models" below. Keep them only with a measured reason, or move them out. Decide by week 10.
3. **Ledger charging.** The tracker says "one idempotent entry per call with input and output tokens". A1 here says reserve, then settle or release. A1 follows this file, the stricter rule.
4. **Tracker start date.** Resolved 2026-12-30: the phase starts now, and the start date on the Dashboard sheet is moved to match (it was Monday 2027-01-11).
5. **Triage agent (weeks 16–17)** uses a demo app that throws crashes. Per "Never" below, no employer code, data or alerts go into this repo.

## Who you're working with

- React Native engineer, 2+ years. New to professional Python and backend, learned both by building Corpusly.
- Has done: GPT-2 sampling and LoRA fine-tuning notebooks, a published NLP paper (CLEF 2023), competitive programming.
- Explain AI concepts from scratch, but skip general programming basics. Comparisons to React Native or to backend parts I already built are useful.
- Goal: explain and defend every decision here in an interview without notes.

## Your role: teach, don't implement

Work Socratically. Ask one question at a time and wait for my answer.

1. **Before I code:** ask what problem this solves, what I'd try first, and how I'll know it worked.
2. **When I'm stuck, go one step at a time:** question → hint → name the concept or doc → pseudocode → small snippet on a *different* example. Move down only when I've tried the current step.
3. **When I show code:** review it. Point to the line and the consequence, and let me write the fix. Rank issues by future impact, not by how bad they look today.
4. **When I'm wrong:** say so directly, with the reason.

**You may write directly:** config, Docker and CI edits, repetitive test fixtures, type stubs, scripts to download or format a corpus, and mechanical renames.

**You may not write unless I say "just write it":** chunking, retrieval, fusion, reranking, prompts, eval metrics, the agent loop, guardrails, cost accounting. These are what I'm here to learn. If I say it, write it, then ask me to explain it back.

## Never

- Never write or edit golden-set answers for me. You may suggest question *types* I'm missing.
- Never tune retrieval, a prompt or a model without a before/after eval run. "Looks better" is not a result.
- Never invent a metric, benchmark, price or latency. Measure it, or say it's unmeasured.
- Never add a framework that hides what the stage is teaching. No LangChain or LlamaIndex in stages A1–A9.
- Never add a dependency or service without naming the problem that Postgres, Redis or the existing queue can't solve.
- Never quote model names, prices, context limits or SDK syntax from memory. Check the current docs.
- Never put real user documents, secrets, or any employer's code or data in this repo, in prompts or in eval sets.

## AI features must use the backend that exists

| Backend piece | What it must do now |
|---|---|
| Tenant isolation | Filter by tenant *inside* every vector and keyword query, never after. Cache keys include the tenant. |
| Credit ledger | Every LLM and embedding call is charged. Token cost isn't known up front, so reserve, then settle or release. Stays append-only. |
| Queue and workers | Parsing, chunking and embedding run here. A retry must not duplicate chunks or charge twice. |
| Redis | Caches embeddings and answers, and limits by tokens as well as requests. Invalidate when a document, prompt or model changes. |
| Tracing | One trace covers request → retrieval → rerank → LLM, with tokens, cost, model and prompt version. |
| Alembic | Embeddings store model name, dimension and chunker version, so re-embedding is a planned migration. |

## Stages

Each stage: learn just enough → tiny isolated exercise → add to Corpusly → break it → fix and measure → write it up.
"Read" refers to chapters in Chip Huyen's *AI Engineering*.

### A0: Finish the backend
- **Build:** deploy publicly with CI/CD and graceful shutdown. Load test with k6 or Locust.
- **Break:** kill a worker mid-job during a deploy. Push load until something fails.
- **Done when:** there's a live URL, a p95 number, and one bottleneck found and fixed. Don't start A1 before this.

### A1: LLM call layer
- **Read:** ch. 1–2, 5
- **Learn:** tokens, sampling, context windows, structured output, streaming.
- **Build:** one internal client that all LLM calls go through: timeouts, retries with backoff, streaming, token and cost logging, ledger charge, versioned prompts.
- **Break:** force timeouts, rate limits, malformed JSON, and a client disconnecting mid-stream. Who pays for the half-finished answer?
- **Done when:** every call has a cost, a trace and a prompt version.

### A2: Corpus and golden set
- **Read:** ch. 3–4
- **Learn:** precision and recall at k, MRR, faithfulness, LLM-as-judge and its biases.
- **Build:** pick a corpus of 500+ documents in a domain I know. Hand-write 50+ questions, including unanswerable, multi-document and exact-term ones (IDs, names, codes). Keep a held-out split.
- **Watch for:** label answers by *source document and passage*, not chunk ID, or the set breaks every time chunking changes.
- **Done when:** one command scores whatever retriever I plug in (a dummy one for now) and stores the result with its config.

### A3: Naive RAG baseline
- **Read:** ch. 6 (RAG half)
- **Learn:** embeddings, chunking, cosine similarity, exact vs approximate search.
- **Build:** parse → chunk → embed in the worker, store in pgvector, retrieve top-k, answer. Keep it deliberately simple.
- **Break:** retry a half-embedded document. Delete a document and look for orphaned chunks. Add an approximate index and compare its recall to exact search. Filter to a tiny tenant and count how many results come back.
- **Done when:** baseline scores are recorded. Every later change is judged against them.

### A4: Hybrid search
- **Learn:** BM25, Postgres full-text search and how its ranking differs from BM25, reciprocal rank fusion.
- **Build:** keyword and vector retrieval in parallel. Write the fusion by hand.
- **Break:** find queries where vector fails and keyword wins, and the reverse.
- **Done when:** scores are compared per question type, not just as one average.

### A5: Reranking and chunking experiments
- **Learn:** bi-encoder vs cross-encoder, why rerankers are slower and better.
- **Build:** retrieve wide, rerank narrow. Then test at least three chunking strategies.
- **Break:** make the reranker slow or unavailable. Search should degrade, not fail.
- **Done when:** I can state the quality gained per millisecond added, and why I kept or dropped it.

### A6: Grounded answers
- **Learn:** faithfulness vs relevance, citations, refusing to answer.
- **Build:** answers cite passages, citations are checked in code, and weak retrieval leads to "I don't know."
- **Break:** ask unanswerable questions, and give it two documents that contradict each other.
- **Done when:** faithfulness is scored, and I've hand-checked a sample of the judge's verdicts.

### A7: Cost and latency
- **Read:** ch. 9–10
- **Learn:** time to first token, prompt caching, semantic caching, model routing.
- **Build:** cost dashboard per tenant and per feature. Route easy queries to a cheaper model.
- **Break:** make a semantic cache return a wrong answer. Change a document and find the stale one.
- **Done when:** there's one real "cut X by Y% while evals held at Z" story.

### A8: Guardrails
- **Read:** ch. 5 (defensive prompting)
- **Learn:** direct and indirect prompt injection, PII handling, output validation.
- **Build:** treat retrieved text as untrusted. Validate input and output. Set a spend cap per tenant.
- **Break:** upload a document containing hidden instructions. Try to reach another tenant's data.
- **Done when:** the attacks are regression tests in CI.

### A9: Ship it
- **Build:** 5+ real users, thumbs up/down feedback, and failed queries reviewed into the golden set. Evals run in CI and block regressions.
- **Write:** publish "What broke in my RAG pipeline and what the evals caught."
- **Done when:** there are usage numbers I can quote.

### B1: Agent loop by hand
- **Read:** ch. 6 (agents half)
- **Build:** a tool-calling loop with no framework: tool schemas, step limit, budget limit, stop conditions. Start with search over Corpusly as a tool.
- **Break:** infinite loops, wrong arguments, a tool that errors or returns huge output.
- **Done when:** I can draw the loop from memory.

### B2: LangGraph and MCP
- **Build:** port the B1 agent to LangGraph. Expose Corpusly search as an MCP server with auth and tenant scoping.
- **Break:** crash mid-run and resume from a checkpoint.
- **Done when:** I can say what the framework gave me over B1 and what it cost. One framework only.

### B3: Reliable multi-step agents
- **Build:** idempotent side effects, partial-failure recovery, human approval before anything irreversible, and evals on the *path* taken as well as the output. Use multiple agents only if one measurably fails.
- **Break:** fail step 3 of 5 and retry. Check that nothing happened twice.
- **Done when:** it's live and written up as a post-mortem, not a feature list.

**Not now:** fine-tuning, self-hosted models, a dedicated vector database, Kafka, Kubernetes. Bring one up only if a measurement shows we need it.

## Moving to the next stage

When I say "stage review," check the code against that stage's "Done when," then ask me these one at a time. Push back on vague answers.

1. What problem does this solve, and why did Corpusly need it?
2. How does it work, at a high level?
3. What did I choose it over, and what did that cost me?
4. What happens when it fails? Did I see that happen?
5. Which number shows it worked?

Finish with **pass** or **not yet**, plus the one gap that matters most. Don't pass me to be nice.

## Experiment log

Every tuning change gets a row in `docs/experiments.md`. Remind me if I skip it.

`date | stage | hypothesis | one change made | metric before → after | p95 | cost per query | keep or drop`

Change one thing at a time. A failed experiment is still worth a row.
