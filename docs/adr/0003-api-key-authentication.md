# ADR 0003: API key authentication details

- Status: Accepted
- Date: 2026-11-27
- Release: 1

## Context
ADR 0001 decided that a request is authenticated by an API key of the form
`lgw_<key_id>_<secret>`, verified with Argon2id, and that the tenant comes only from the
key. This ADR records the details that decision left open: the exact key format, how failures
are reported, and the limits of the implementation. Several of them are limitations on
purpose, and a reader should find them here rather than discover them.

## Decision

**Key format.** `lgw_` + `key_id` + `_` + `secret`. The `key_id` is 16 characters of unpadded
lowercase base32 (`[a-z2-7]`, from 10 random bytes). The secret is 43 characters of
URL-safe base64 (`[A-Za-z0-9_-]`, from 32 random bytes). The `key_id` has no `_` on purpose:
the secret can contain `_`, so the only unambiguous way to split the key is a fixed-length,
underscore-free `key_id`. The format is checked with one anchored full match; anything else is
a malformed key. The `api_keys` table repeats the `key_id` format as a CHECK constraint, and
accepts only `$argon2id$` hashes, so a bad row cannot be stored by mistake.

**Order of checks for `POST /v1/generate`.** Authenticate, then check the content type, then
read the body (with a size cap, see below), parse and validate it, then check the model
allowlist, then call the handler.
FastAPI decodes a request body before it runs dependencies, so a dependency-based check would
answer unauthenticated malformed JSON with 422. The route therefore takes the raw `Request`
and authenticates first. An unauthenticated caller never gets their body parsed, and learns
nothing about the schema. A test sends every `/v1` operation a keyless request and requires
the byte-identical 401, so a future route that forgets to authenticate fails CI.

**One failure for every credential problem.** A missing, malformed, unknown, wrong-secret,
revoked or no-longer-valid key (its application moved to another tenant in config) all return
the same 401 `unauthenticated`: same status, headers and body. The revocation and tenant checks
run after the Argon2 verification, so a revoked key costs the same as a wrong secret.

**The dummy hash reduces timing signals; it is not constant-time.** When the `key_id` is
unknown, the gateway still runs one Argon2 verification, against a hash created at startup
with the same parameters as real keys. This removes the largest difference between "no such
key" and "wrong secret" (one skips the hash, the other does not). It does not make the two
paths take identical time: the database lookup, the row handling and thread scheduling still
differ. We do not claim constant-time behaviour or that timing attacks are eliminated. The
`key_id` is not a secret (it appears in the ledger), and the secret has 256 bits of entropy,
so a timing signal on key existence is a low risk.

**The Bearer scheme is case-sensitive in v1.** Only `Bearer ` is accepted. `bearer ` is
rejected with 401, although HTTP says auth schemes are case-insensitive. This is deliberate
for v1 and is not to be changed without a new ADR: the contract is strict and tested, and
accepting more spellings later is additive, while accepting them now and removing them is not.

**The semaphore is per process, and a cancelled request can release it early.** Argon2
verification runs in a worker thread behind an `asyncio.Semaphore`; the limit is a fixed
setting (`LLMGW_AUTH_CONCURRENCY`, default 2), not `os.cpu_count()`, which ignores container
CPU limits on Python 3.12. With N gateway processes, up to N times the limit run at once.
If a request is cancelled (for example the client disconnects) while its verification is
running, the `async with` block releases the semaphore, but the thread keeps running until it
finishes. The number of verifications actually running can therefore briefly exceed the limit.
Accepted for R1: the excess is bounded by the number of cancellations in flight and the
executor's thread cap, and each verification is short.

**A database error during the key lookup returns 503 `ledger_unavailable`, not 401.** If the
key table cannot be read, the gateway cannot honestly say the key is invalid. Returning 401
would tell a client to fix a credential that is fine, and would hide an outage. The request
fails closed: nothing after authentication runs. The log records only the exception type.
A stored hash that cannot be verified at all (corrupt) returns the normal 401 but logs
`auth_stored_hash_invalid` with the exception type only, so operators see it.

**All SQL is schema-qualified (`llm_gateway.api_keys`).** The local bootstrap script sets
`search_path` for both database roles, but R2 runs against an existing PostgreSQL server with
no such initdb step, so the role's `search_path` is not guaranteed. No query, migration, admin
command or test relies on it. A test runs the real auth query with `search_path` forced to
`public`, and the admin tool's tests run it the same way.

**The raw body is read after authentication, in chunks, with a cap (Prompt 1.5).** This
replaces the earlier "no size cap yet" limitation. The order is now: authenticate, content
type, capped body read (413 `input_too_large`), parse and validate (422), model allowlist
(403), the input's UTF-8 byte limit (413). The cap is derived from the authenticated tenant's
`max_input_bytes` (6 × that plus 16 KiB, because JSON escaping can turn one input byte into six
body bytes). A `Content-Length` above the cap is refused without reading; otherwise the bytes
actually received are counted and the read is abandoned as soon as the cap is crossed, so a
chunked body or a false `Content-Length` cannot make the gateway buffer an unbounded body.
Unauthenticated callers still cannot make it read anything: their body is never read. Not
covered: the HTTP server's own header and connection limits, and slow-body (slowloris)
clients; those belong to the deployment (R2).

**The route sweep uses OpenAPI.** Routes are discovered from `/openapi.json`, because in this
FastAPI version `include_router()` does not put plain routes in `app.routes`. A route declared
with `include_in_schema=False` is therefore not covered by the sweep. Do not use that flag under
`/v1`.

**Keys are created by an admin script, not an API.** `python -m llm_gateway.admin create-key`
connects as the migration role, the only role that can INSERT into `api_keys`. It stores the
hash, prints the key once to stdout, and prints only an exception type on failure. The runtime
role has SELECT only, so a compromised gateway process cannot create or alter keys.
Authentication rejects a key whose `revoked_at` is set (tested), but R1 has no revocation tool
or workflow and no key expiry. Setting `revoked_at` is a manual database step with the
migration role, not a supported or reviewed procedure.

## Alternatives considered
| Option | Why not |
| --- | --- |
| A `key_id` that may contain `_` (e.g. a UUID with underscores, or a free-form name) | Splitting `lgw_<key_id>_<secret>` becomes ambiguous, because the secret can also contain `_` |
| Authentication as a FastAPI dependency | FastAPI parses the body first, so malformed JSON would get 422 before auth runs |
| Authentication as middleware on the `/v1` prefix | Covers new routes automatically, but a path-matching mistake silently skips auth (fails open) |
| A check inside the 422 exception handler | Puts the security decision in an error path and can hash twice for one request |
| 401 when the key lookup fails | Hides an outage and tells the client to change a valid credential |
| Skipping the Argon2 verification for an unknown `key_id` | Makes key existence obvious from response time |
| Case-insensitive `Bearer` | Allowed by HTTP, but widening later is additive and narrowing is not; v1 stays strict |

## Consequences
- Good: one 401 for every credential failure, and the tenant can only come from a stored key.
- Good: a compromised runtime process cannot create keys (SELECT only).
- Bad / trade-off: key-existence timing is reduced, not removed. Argon2 verification time per
  request is not measured yet (ADR 0001).
- Bad / trade-off: the semaphore is per process and can be exceeded briefly by cancellations.
- Bad / trade-off: no revocation tool or workflow (the revoked state itself is enforced); the route sweep misses routes hidden from OpenAPI; no
  slow-body protection in the app.
- Follow-up work: a revoke command; measuring Argon2 latency and, only if needed, a
  verified-key cache (backlog).

## How this is tested
- Unit (no database): key parsing for every malformed shape; Argon2 round-trip; an unknown
  `key_id` runs exactly one verification, against the dummy hash; a malformed header skips the
  database and hashing; a revoked key still pays a real verification; a corrupt stored hash
  returns 401 and logs only the exception type; the semaphore never exceeds its limit; the
  default limit is 2.
- Integration (real PostgreSQL): every credential failure returns the byte-identical 401, and
  the handler spy shows zero calls; without a key, malformed JSON, an empty body and a wrong
  content type also return that 401; a client-sent `tenant_id` is rejected with 422 and not
  echoed; tenant hints in headers or the query are ignored; a model outside the allowlist
  returns 403 with the same body whether it is unknown or merely not allowed, and the spy is not
  called; a lookup failure returns 503.
- The route sweep, plus a test that a deliberately unauthenticated throwaway route is flagged.
- `api_keys`: the runtime role cannot INSERT, UPDATE, DELETE or TRUNCATE; the CHECK constraints
  reject bad rows; the auth query works with `search_path` forced to `public`.
- The admin tool, run as a subprocess in a clean environment: the key is printed once and only
  a hash is stored; failures print no part of the connection string.
- A log-leak test: the key, secret, stored hash, `Authorization` value and prompt text never
  appear in logs or in the admin tool's stderr.
