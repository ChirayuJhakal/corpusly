# Redis: a measured cache, invalidation after commit, login rate limiting, failing open

## What this stage closes
Before it:
- `GET /balance` ran a `SUM` over the whole ledger on every request, so it got slower as the ledger grew;
- login had no rate limit, so online password guessing was limited only by Argon2's cost.

Now:
- the balance read is cached, and every write path invalidates it after its commit;
- failed logins are counted per email and per IP;
- Redis is a soft dependency: with it down, every route still answers correctly.

Commits: `ab7212b` (measure, cache, invalidation, race script), `ec0fe56` (rate limit, fail-open).

## Measure before caching
`scripts/measure_requests.py` runs the app in-process, sends one request at a time, and splits each request's DB time into the user lookup, the role lookup, and the route's own SQL. Medians on local Postgres with 10,000 ledger entries:

| Route | p50 | user lookup | role lookup | route SQL | auth share |
|---|---|---|---|---|---|
| `GET /auth/me` | 1.87 ms | 0.33 | — | — | 18% |
| `GET /workspaces/{id}` | 2.79 ms | 0.31 | 0.18 | 0.19 | 18% |
| `GET …/documents/{id}` | 3.09 ms | 0.32 | 0.17 | 0.19 | 16% |
| `GET …/balance` | 6.27 ms | 0.37 | 0.19 | **3.14** | 9% |

With 1 ms of simulated network delay per statement, the two auth lookups become about 1.4 + 1.3 ms, 36–43% of a workspace route.

The balance `SUM` as the ledger grows:

| Ledger entries | 10,000 | 100,000 | 1,000,000 |
|---|---|---|---|
| `SUM` | 3.1 ms | 7.7 ms | **81 ms** (request p50 89.5, p95 101.8 ms) |

Every other route stays flat.

## What to cache, and what never to
- **Not the auth lookups.** They cost about 0.5 ms together, and a Redis call has a round trip too, so caching them saves almost nothing. The cost would be real: the user lookup is what makes a deleted user's token stop working (a JWT can't be revoked), and the role lookup is what removes a demoted member's access. Cached, both keep working for the TTL.
- **The balance read.** It is the one cost that grows, and a slightly stale displayed balance is acceptable.
- **Debit never reads the cache.** It checks funds with a fresh `SUM` under the `FOR UPDATE` lock. With a cached value: the balance is 100; debit A for 80 reads 100 and commits; debit B for 80 reads the stale 100 from Redis before the delete lands and also commits: **−60**. The lock serialises Postgres reads; Redis is outside it.

The rule: cache a read only if it is expensive, read much more often than written, and a stale answer is acceptable. The auth lookups fail the first and third.

## The cache
- **A layer that wraps the repository, not code inside it.** `LedgerRepository.debit` calls `get_balance`, so a cache inside `get_balance` would hand debit the cached value. `CachedBalance` (`cache/balance.py`) wraps the repository, and only `GET /balance` receives it; debit and credits take `LedgerRepository` directly.
- **Read-through:** `GET balance:{workspace_id}`; on a miss, `SUM`, then `SET … EX 60`. Redis stores strings, so a hit is converted back with `int()`.
- **The client** is created once at import, like the engine; creating it doesn't connect. Tests use Redis database 15, flushed before each test, with a guard that refuses any other database (the same idea as the Postgres guard).

| `GET /balance` | p50 before | p50 after | statements |
|---|---|---|---|
| 10,000 entries | 6.27 ms | 2.96 ms | 3 → 2 |
| 1,000,000 entries | 89.5 ms | **2.75 ms** | 3 → 2 |

A miss still pays the full `SUM` plus one Redis write.

## Invalidation: after the commit, never before
Without invalidation, `test_debit_more_than_balance_is_refused_and_writes_nothing` failed: `GET /balance` returned 50 after a debit to 0.

**Deleting before the commit is a race:**
1. Debit A inserts −50 but hasn't committed.
2. A's route returns and deletes the key.
3. Reader B misses and runs `SUM`. Under READ COMMITTED it doesn't see A's row, so it caches the old balance.
4. A commits. Nothing deletes the key again.

**Where "after the commit" is in this code:**
- `get_session` is `with SessionMaker.begin() as session: yield session`. The commit happens when the `with` exits, so code after the `with` block runs only after a successful commit. If the commit raises, it never runs, which is right: nothing changed.
- The end of the route is before the commit.
- A second `yield` dependency is also before the commit: FastAPI tears dependencies down in reverse order, so its cleanup runs before `get_session`'s.

**The mechanism:** `grant` and `debit` call `invalidate_on_commit(session, key)`, which only records the key in `session.info` (not a Redis call, so the repository never touches the cache). After its `with` block, `get_session` deletes the recorded keys. A refused debit rolls back and deletes nothing, and the cached value is still right.

**Found while building it:** a circular import (repository ↔ cache, fixed by moving the key function to `cache/keys.py`); the session not passed to the cleanup; `delete(None)` and `delete({...})` both raising `DataError` (read-only requests record no keys; a set has to be unpacked).

**Tests** (`tests/test_balance_cache.py`): a read is cached with a TTL; a grant and a debit each delete the key; a refused debit keeps it; and debit with a planted cached balance of 1,000,000 on a workspace holding 10 still gets 409 "has 10 credits". Each of these bugs fails its test: no invalidation in grant, none in debit, no cleanup in `get_session`, debit reading the cache.

## The cache-aside race the TTL bounds
Delete-after-commit still leaves a gap. A miss is two steps, `SUM` then `SET`. If a write commits and deletes in between, the delete finds nothing and the `SET` stores the pre-write balance.

`scripts/race_balance_cache.py` pauses the reader between the two steps and lets a debit of 30 commit in the gap. The debit's delete ran (`key exists now: False`); there was nothing to delete yet.

| TTL | Cache | Postgres | Wrong for |
|---|---|---|---|
| 60 s | 600 | 570 | 60.1 s |
| 5 s | 100 | 70 | 5.1 s |
| none | 100 | 70 | still wrong after 10 s: forever |

How often it happens unforced (500 rounds, a read and a debit started together):

| `SUM`-to-`SET` gap | Stale rounds |
|---|---|
| 0 ms (in-process) | 0–1 |
| 1 ms | 56 (11%) |
| 5 ms | 500 (100%): a whole debit fits in the gap |

**Decision: keep the 60 s TTL as the bound.** The value is display-only and debit never reads it.
- A distributed lock (`SET NX`) held across `SUM`→`SET` and commit→delete would close the gap, but makes balance reads wait on in-flight debits, and adds lock-expiry and crashed-holder failure modes.
- A version counter checked with `WATCH`/`MULTI` (optimistic, like the stage 5 choice between `FOR UPDATE` and SERIALIZABLE) would close it with no waiting: writes `INCR` a version after commit, and the reader's `SET` is skipped if the version moved. It costs a Redis write per grant and debit. It's the fix if the bound ever has to be zero.

## Login rate limit
**Two independent counters of failed logins,** each a fixed 15-minute window starting at the first failure:

| Key | Counts | Limit | Stops |
|---|---|---|---|
| `login:fail:email:{email}` | failures for this email, from any IP | 10 | guessing one account from many IPs |
| `login:fail:ip:{ip}` | failures from this IP, for any email | 50 | spraying one password across many emails |

Each limit alone is bypassed: rotating proxies beat the IP limit, and spraying across emails beats the email limit. Each covers the other's gap. Many emails from many IPs (a botnet spraying) triggers neither; there is no CAPTCHA or IP reputation. Per IP is looser because an office behind NAT shares one address.

**Rules, and why:**
- **Check before the user lookup and Argon2.** A blocked attempt costs one Redis round trip (2.5 ms) instead of the user lookup plus Argon2 (39.9 ms), and the answer doesn't depend on whether the account exists.
- **Count unknown emails the same way.** Otherwise real emails get `401 ×10, 429` and unknown ones get 401 forever, and the 429 reveals which emails have accounts. This is the stage 6 enumeration leak again, through the status code.
- **Normalise the email first,** with the same function the users table uses (`security/emails.py`). Otherwise `ALICE@x.com` gets its own 10 attempts.
- **`INCR` + `EXPIRE … NX` in one pipeline** (`MULTI`/`EXEC`). Sent separately, a crash in between leaves a counter with no expiry: a permanent lockout. Without `NX`, every failure restarts the window, so someone who mistypes every 10 minutes is eventually locked out.
- **A success resets the email counter, never the IP counter.** Only someone with the password can reset the email counter. An IP reset would let an attacker with their own account log in every few guesses and never trip the IP limit.
- **`Retry-After`** is the longest TTL among the keys at their limit; a key under its limit doesn't count.
- **Lockout as a weapon:** anyone can lock a known email out for 15 minutes by failing 10 times. The short window limits it; there is no unlock flow.

**Against the real server, one IP:**

| Scenario | Result |
|---|---|
| Real email, 11 wrong | `401 ×10`, then `429`, `Retry-After: 900` |
| Correct password while blocked | `429` |
| Unknown email, 11 attempts | the same: `401 ×10`, then `429` |
| `RL-…@Example.COM ` after the block | `429` (same counter) |
| 9 wrong, success, 9 wrong | all `401` (email counter reset) |
| Spray across new emails, IP counter at 38 | `401 ×12`, then `429` from the 51st failure |

Before: unlimited, about 25 guesses per second per account (Argon2 only), roughly 22,000 per 15 minutes. After: 10 per account and 50 per IP per 15 minutes.

**Found while building it:** `retry_after` incremented on every attempt (correct logins counted, and with no `EXPIRE` the key never expired: a permanent lockout after 10 logins); `str > int` comparisons; `>` instead of `>=` (11 attempts allowed); the TTL of a non-blocking key used for `Retry-After`; and a key expiring between `GET` and `TTL` giving `Retry-After: -2`.

**Tests** (`tests/test_login_rate_limit.py`, 9 tests). TestClient's `client=(ip, port)` sets the client IP. Each of these bugs fails a test: `>` for `>=`, no `NX`, `min` for `max`, a success resetting the IP counter, no normalisation, counting only real accounts, no IP counter, checking after Argon2.

## Redis down: fail open
**Postgres is a hard dependency:** nothing works without it, so the app still refuses to start without it. **Redis is a soft one:** without it, the balance comes from the `SUM` and login works unlimited. So every Redis call fails open, catching `RedisError` only (a real bug still crashes), and logs a warning so an outage that switches the limit off is visible.

| Request, Redis stopped | Before | After |
|---|---|---|
| Startup | `ConnectionError`, startup failed | starts, one warning |
| `GET /balance` | 500 | 200 from the `SUM` |
| `POST /debits` | **500 after committing** | 200 |
| `POST /credits` | **500 after committing; the client's retry granted again (SUM 120 → 170)** | 200 |
| Login, right or wrong | 500 | 200 / 401, no limit |
| `/auth/me`, `GET /workspaces/{id}` | 200 | 200 (no Redis) |

**The 500 after commit was the dangerous one.** The post-commit delete raised after the write was saved, so the client saw an error for a write that happened and retried. The retried debit was safe: the same `Idempotency-Key` replayed the original entry. Credits has no idempotency key, so the retry granted the credits twice. The delete now logs and continues; a key it couldn't delete is stale for up to 60 s (pinned by a test).

**Timeouts and retries.** Failing open only helps if the call fails fast. Per failing call:

| Client settings | Redis stopped (refused) | Unreachable host |
|---|---|---|
| redis-py defaults (no timeout, 3 retries with backoff) | — | 5.0 s |
| 0.25 s timeouts, default retries | 3.7 s | 7.5 s |
| 0.25 s timeouts, **no retries** | **0.002 s** | **0.25 s** |

The retries were the real cost: they multiplied the timeout. Retrying is pointless when the fallback is the recovery, so the client has `retry=Retry(NoBackoff(), retries=0)`. The `tests/test_redis_down.py` suite went from 132 s to 1.4 s with that change. 0.25 s is generous for a local Redis (well under 1 ms per call) and bounds what an unhealthy one costs; a login makes 2–4 calls.

**Recovery:** with Redis started again and no app restart, the next balance read cached, the next debit deleted the key, and the rate limit returned (`401 ×10`, then `429`).

**Tests** (`tests/test_redis_down.py`, 5 tests): a client pointed at a closed port stands in for a stopped Redis.

## Costs and open items
- **Credits has no idempotency key.** Any failure after its commit (a network drop, a crash before the response) can still lead to a double grant on retry. Fail-open removed the Redis cause, not the problem.
- **One warning per request during an outage** is a lot of log lines under real traffic. Sampling or rate-limiting the logs belongs to the observability stage.
- **Behind a proxy, `request.client.host` is the proxy,** so every user shares one IP counter. Trusting `X-Forwarded-For` safely belongs to the deploy stage.
- **While Redis is down there is no login limit.** Anyone who can knock Redis over turns the limiter off.
- **The cache-aside race** is bounded at 60 s, not closed. The version check is the documented fix.
- **`REDIS_URL` must be set** wherever the app runs (CI later), like `JWT_SECRET`.
- **Scripts:** `race_debits.py` and `measure_list.py` predate auth and get 401s.
- **Suite time** is about 28 s, mostly Argon2 in login-heavy tests (50 logins in the spray test).
