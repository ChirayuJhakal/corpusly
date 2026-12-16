# Auth & multi-tenancy: passwords, JWT by hand, roles, tenant isolation

## What this stage closes
Before it, anyone could call any route:
- `POST /credits` let anyone grant credits to any workspace;
- `GET /workspaces/` listed every tenant's workspaces.

Now:
- every route needs a bearer token;
- every workspace route needs a membership with a high enough role;
- every child resource is also scoped by `workspace_id` in the repository.

Commits: `c089dd7` (tables), `9a6c60f` (passwords), `6bfa830` (signup/login), `137bd76` (JWT, current user), `269fb19` (roles, wiring), `f1c77a6` (isolation tests).

## Data model
- **`users`:** uuid PK, `email` UNIQUE, `hashed_password`. `CHECK (email = lower(email))`, with emails normalised (strip + lowercase) in the repository.
  - The CHECK is the backstop: a code path that skips normalisation fails loudly instead of creating a second account for `Alice@X.com`.
- **`members`:** the user ↔ workspace many-to-many, with a role (`owner` / `editor` / `viewer`).
  - It's an association table with its own column, so it is a model, not a bare join table.
  - PK `(user_id, workspace_id)`.
- **Indexes on `members`:** no extra index. Both queries use the leading column of the PK:
  - `get_role(user_id, workspace_id)` filters on both columns;
  - listing "my workspaces" filters on `user_id`.

  A query on `workspace_id` alone (e.g. "list a workspace's members") would need its own index. No such query exists yet.
- **Alembic autogenerate missed the `CHECK` again** (the same as in the ledger stage): it doesn't detect check constraints. Migration `6cff223f8089` was written by hand.

## Passwords: Argon2id
- **Why not SHA-256:** a fast hash is the wrong tool. A GPU computes billions per second, so a leaked table of SHA-256 hashes is cracked by brute force.
- **Why Argon2id:** it is deliberately slow and **memory-hard**. Each guess needs 64 MiB, which removes the GPU's advantage.
  - Defaults: m=65536 KiB, t=3, p=4. About 38 ms per hash here.
- **Salt:** a fresh random salt per `hash()`, stored inside the hash string. The same password hashed twice gives different strings, and no precomputed table covers every salt.
- **A corrupt stored hash:** `verify` returns `False` (wrong password, not a 500) and logs an error. The log line contains neither the password nor the hash.
  - Found on the way: Alembic's `fileConfig` disables every existing logger by default, so the error was silently dropped inside tests. Fixed with `disable_existing_loggers=False` in `alembic/env.py`.

## Login: no user enumeration, by response or by timing
- **Same response:** an unknown email and a wrong password return the same 401, with the same body: `"invalid email or password"`.
- **Same time:** the same response wasn't enough. 30 logins each, against a local server:

| Code | Unknown email | Wrong password |
|---|---|---|
| Returns early when the user is missing | **2.4 ms** | 42.8 ms |
| `if user is None or not verify(...)` | **2.4 ms** | 40.7 ms |
| Verify against a `DUMMY_HASH` when the user is missing | 43.7 / 35.3 / 35.8 ms | 35.6 / 35.4 / 35.0 ms |

- **What the second row shows:** merging the two checks into one `if` changed nothing. `or` stops as soon as the left side is true, so Argon2 still never ran.
- **The fix:** `DUMMY_HASH` is made with `hash_password` at import, so it has the same parameters, and the same cost, as real hashes. It can never let anyone in, because the `user is None` check still fails.
- **The regression test** asserts the cause, not the time: it counts `verify_password` calls for an unknown email. A timing test would be flaky.
- **Still open: signup leaks.** A duplicate email gets 409, which tells the caller the email has an account. The usual fix is a neutral reply plus email verification, and there is no email delivery yet.

## JWT, by hand
`security/tokens.py` uses `hmac`, `hashlib`, `base64` and `json` only. It's written by hand to learn the mechanism. A product would use PyJWT behind the same two functions, and the tests should pass unchanged.

- **Format:** `base64url(header).base64url(payload).base64url(HMAC-SHA256(secret, header.payload))`.
- **Payload:** `sub`, `iat`, `exp`, as integer Unix seconds, 15-minute TTL.
- **The payload is readable by anyone, but they can't change it.**
  - It is encoded, not encrypted, so nothing secret goes in it.
  - An edit breaks the signature, and a valid signature can't be recomputed without the secret.
- **The secret** comes from `.env` (`JWT_SECRET`, `secrets.token_urlsafe(64)`) and is never committed. If it leaks, anyone can issue a token for any user.

**`decode` order:**
1. **Exactly 3 parts.**
2. **The header's `alg` must be `"HS256"`.** The server decides the algorithm, never the token. A header saying `"none"` would otherwise mean "skip the signature check", which is the classic alg-none forgery.
3. **`hmac.compare_digest` on the signature.**
   - `==` stops at the first differing byte, so response timing reveals how many leading bytes of a guess are right, and the signature can be guessed one byte at a time.
   - The signature is computed over the **received bytes**. Re-serialised JSON can differ in spacing or key order, and then a valid token fails.
4. **Only now parse the payload and check `exp`.**

**Errors:** only decoding errors become `InvalidToken`. A real bug (e.g. a `TypeError`) still crashes instead of looking like a bad token. During review, a catch-all `except Exception` had been hiding a `str` key passed to `hmac.new`.

**Tests:** 13 tests. Putting each bug back fails a test:
- no `alg` check;
- no `exp` check;
- `exp` off by one;
- signing only the payload;
- the TTL in days (`timedelta(15)`).

`==` instead of `compare_digest` can't be caught by pytest.

## The current user
`get_current_user`:
1. read the bearer header;
2. decode the token;
3. `sub` must be a UUID string;
4. the user must still exist.

Every failure gets the same 401 with `WWW-Authenticate: Bearer`.

- **Why look the user up:** a signature proves the server issued the token, not that the account still exists. A JWT can't be revoked, so without the lookup a deleted user keeps access until `exp`.
- **Found while checking:**
  - an untyped `GET /auth/me` returned `hashed_password` to the client. The declared response type (`UserSchema`) is the real guard: Pydantic serialises by the declared type.
  - an unhandled `InvalidToken` and `payload.sub` (on a dict) each gave 500s.
  - a malformed `sub` reached Postgres (`DataError`, a 500).

## Roles: 404 vs 403
- **A non-member gets 404,** with exactly the same body as an unknown workspace id. A 403 would confirm that the workspace exists. One `members` lookup gives both cases the same answer from the same single query.
- **A member below the route's role gets 403.** They already know the workspace exists, so it reveals nothing, and it tells them what they need.
- **Roles are compared by rank** (viewer 1 < editor 2 < owner 3), so each role can do everything below it.

| Route | Minimum role |
|---|---|
| Read workspace, list/read documents, balance | viewer |
| Add/rename documents, debit | editor |
| Grant credits | owner |

**Why a dependency factory, `require_role(minimum)`.** FastAPI turns every plain parameter of a dependency into a request parameter.

I tried a one-function `require_role(minimum, ...)` on a scratch app, with the caller a viewer on an owner-only route:

```
openapi params: ['minimum in query', ...]
?minimum=owner  -> 403
?minimum=viewer -> 200   (the viewer chose its own bar)
```

The factory runs once at import and returns a closure whose parameters are only what the request should supply: `workspace_id` from the path, the user, the repository. `minimum` is out of reach.

**The same mechanism caused a wiring bug.** `WorkspaceViewer` on `GET /workspaces/` (no `workspace_id` in its path) made `workspace_id` a *required query parameter*. That route takes the current user instead, and the repository joins through `members`.

**Creating a workspace:** the workspace row and the creator's `owner` row are inserted in one transaction.
- A workspace with no members would be unreachable, since every route 404s non-members.
- Found while checking: the owner row was first built before the flush, so `workspace_id` was still NULL (it comes from `gen_random_uuid()` via `RETURNING`), and `NotNullViolation` followed. The rollback removed the workspace too, which shows the single transaction working.

## Tenant isolation: two layers, two different attacks
A document URL carries two ids, `/workspaces/{workspace_id}/documents/{document_id}`, and the caller chooses both.
- The membership check validates the first.
- Only the repository's `WHERE workspace_id = …` ties the second to the first.

**Gate 3.** Bob owns a document named `bob-secret`. Alice tries both URL shapes, with each layer removed in turn:

| Code | Alice's ws + Bob's doc | Bob's ws + Bob's doc |
|---|---|---|
| Both layers | 404 | 404 |
| No `workspace_id` filter in `DocumentRepository.get` | **200, `bob-secret`** | 404 |
| No membership check on `GET` document | 404 | **200, `bob-secret`** |

**Each layer stops a different request, so neither is a backup for the other.** This is the confused-deputy shape: authorise one id, fetch by another.

**Test coverage:**
- Before `tests/test_isolation.py`, each break was caught by one test only. Breaking the `update` filter or the `PATCH` membership check was caught by no cross-tenant test at all.
- Now 6 tests cover read and rename through both URL shapes, the list, and a control. Each of five breaks (the filter in `get` / `update` / `list_for_workspace`, the membership check on `GET` / `PATCH`) fails exactly its own test.
- Ledger routes take no child id, so the membership check alone covers them.

**Other tests:**
- A route × role matrix (8 routes × outsider/viewer/editor/owner) checks 404/403/200 on every route. Each was mutation-checked:
  - credits open to editors;
  - debits open to viewers;
  - adding a document open to viewers;
  - the list not filtered by user;
  - the creator not made owner.
- 116 tests pass.

## Costs and open items
- **Suite time** went from about 4 s to about 17 s. Every test now signs up and logs in users, and each runs Argon2. Cheaper Argon2 parameters in tests only would fix it.
- **Workspace names are UNIQUE across all tenants,** so the 409 tells one tenant that another's workspace name exists. Per-owner uniqueness (or none) needs a migration; undecided.
- **Tokens:**
  - No refresh tokens and no revocation. The 15-minute TTL plus the user lookup are the only limits.
  - `JWT_SECRET` must be set wherever the app runs, CI included.
  - No rate limit on login, so online password guessing is limited only by Argon2's cost. That belongs to the Redis stage.
- **Swagger's Authorize button doesn't work:** `OAuth2PasswordBearer` sends form fields, and login takes JSON.
- **Memberships other than the creator's** are inserted directly in tests; there is no invite endpoint.
