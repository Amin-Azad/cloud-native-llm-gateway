# ADR 0002: Spend ledger, reservations and idempotency

- Status: Accepted
- Date: 2026-11-26
- Release: 1

## Context
A tenant's budget must not be overspent, even when many requests arrive at once through
several gateway processes. The real cost of a model call is known only after the call. The
call takes seconds. Sometimes its outcome is unknown, for example when the provider times
out after it may already have billed. A plain "check balance, then call" approach lets
parallel requests all pass the check. Holding a database transaction open during the call
would make a slow provider exhaust the database's connections and locks.

## Decision
A PostgreSQL 17 ledger, accessed with async psycopg at READ COMMITTED. The gateway
**reserves** an upper-bound cost in a short committed transaction, calls the provider with
**no transaction open**, then **settles** in a new transaction. Money is `bigint` micro-USD.
Config strings are parsed as `Decimal` and converted exactly; floats are never used.

### Tables and constraints
- `budget_periods`, PK `(tenant_id, period_start)`. Columns: `budget_limit_micro_usd`,
  `reserved_micro_usd`, `settled_micro_usd`, `uncertain_micro_usd`. All are
  `CHECK (≥ 0)`. `period_start` must be the first day of a month. This row is the lock that
  serializes spending for one tenant and period.
- `requests`, PK `id` (UUID). Columns: `tenant_id`, `app_id`, `key_id`
  (FK → `api_keys`), `model`, `provider`, `pricing_version`, the two per-1k prices used,
  `budget_period`, `max_output_tokens` (the effective cap), `input_bytes`, `state`,
  `estimated_micro_usd`, `worker_id`, `error_code`, `created_at`, `finished_at`, and the
  amounts below, which are kept apart on purpose:
  - **settled** (state `settled` only): `settled_micro_usd`, `input_tokens`, `output_tokens`;
  - **uncertain** (state `unknown` only): `uncertain_micro_usd`, the amount booked into the
    `uncertain` counter;
  - **reported** (over-bound `unknown` only; untrusted evidence): `reported_input_tokens`,
    `reported_output_tokens`, `reported_cost_micro_usd`, `usage_breach`
    (`output_cap` | `input_bound` | `both` | `estimate_exceeded`) and `cost_anomaly` (bool).
  - `FK (tenant_id, budget_period) → budget_periods`.
  - `idempotency_key` / `payload_hash` and `UNIQUE (tenant_id, idempotency_key)` are added by
    the idempotency migration (`0004`), not by the ledger migration. NULL keys won't
    conflict; key length ≤ 128; `payload_hash` is 64 hex characters and required when a key
    is set.
  - `CHECK state IN ('reserved','settled','released','unknown')`.
  - All money and token columns `CHECK (≥ 0)`.
  - One per-state `CHECK` fixes the shape of every state, so a half-written transition cannot
    exist: `reserved` has no settled, uncertain, token, reported or `finished_at` value;
    `settled` has settled amount, tokens and `finished_at`, and no uncertain amount;
    `released` has `finished_at` and nothing else; `unknown` has `uncertain_micro_usd ≥
    estimated_micro_usd` and `finished_at`. Reported usage requires a recorded breach.
  - **Counter invariant** (checked after every integration test): per tenant and period,
    `reserved` = Σ `estimated` of `reserved` rows, `settled` = Σ `settled_micro_usd` of
    `settled` rows, `uncertain` = Σ `uncertain_micro_usd` of `unknown` rows.
- `api_keys`: see ADR 0001.

There are no prompt or response columns. Prices are copied onto the row, so settlement uses
the reservation's prices even if `models.yaml` changes. `worker_id` (host + process + boot
id) shows which gateway process owns an in-flight reservation.

**Ranges.** Config validation rejects these instead of rounding:
- budgets with more than 6 decimal places, negative budgets, or budgets above a fixed
  ceiling (USD 1,000,000);
- prices that are not non-negative integers.

Every computed amount is checked against the `bigint` range before it is written.

### States and amounts
| State | Meaning | Counted in | Next |
| --- | --- | --- | --- |
| `reserved` | Reservation committed; call in flight, or the worker died | `reserved` (estimate) | `settled`, `released`, `unknown` |
| `settled` | Provider succeeded; real cost known | `settled` (actual) | final |
| `released` | Provider shown not to have billed | nothing | final |
| `unknown` | Outcome ambiguous; may have been billed | `uncertain`: the estimate, or the reported cost if that is larger (see "Over-bound usage") | only by an operator after checking provider records (not in R1) |

Available = `budget_limit` − reserved − settled − uncertain. A request is admitted only if
its estimate fits. **Every state transition and its counter update happen in one
transaction:**
1. a guarded `UPDATE requests … WHERE id = $1 AND state = 'reserved' RETURNING …`;
2. the counters change **only if that update returned a row**.
A retried or concurrent settle therefore cannot move counters twice.

### Budget limit consistency
The first reservation in a period creates its `budget_periods` row, using the tenant's
configured limit. Every later reservation compares the configured limit with the stored
one. On a mismatch, for example two processes running different config, the request is
rejected with 503 `budget_config_mismatch` and logged. The stored value is never
overwritten. R1 has no budget administration: a changed budget takes effect from the next
period.

### Estimate (upper bound) and its limits
- Output tokens = min(request cap, tenant limit, model limit). The provider is called with
  that cap.
- Input tokens = the UTF-8 byte length of the input.
- Cost = ⌈tokens × price_per_1k ÷ 1000⌉ per component, in integer arithmetic, then the two
  components are added. **The same rule prices the settlement** (actual tokens, the
  reservation's stored prices). Rounding up on both sides means rounding never undercharges,
  and because the rule is monotonic, usage within the bounds can never cost more than the
  estimate.
- **R1 (mock):** the mock's token accounting is defined so that input tokens ≤ byte length
  and output tokens ≤ cap. Actual cost therefore can never exceed the reservation, and a
  test enforces this.
- **Not a universal bound.** Real providers add message and format overhead, use their own
  tokenizers, and have their own billing rules. R2 revisits the estimate per provider.
- **If a provider reports usage above a bound**, the result is not trusted and is not
  settled as an ordinary success: see "Over-bound usage" below. (This replaces the earlier
  rule "settle records the true cost and sets `cost_anomaly`".)

**Guarantee, qualified:** admission never lets reserved + settled + uncertain exceed the
limit, **provided actual usage stays within the estimate**. This holds by construction in
R1. With real providers, any overspend is limited to the estimation error of requests
already in flight. It is flagged, and no new request is admitted after it.

### Flow
1. **Validate** (no DB writes): auth, model allowlist, `max_input_bytes`, output cap.
   `max_input_bytes` limits the **UTF-8 byte length** of `input` (renamed from
   `max_input_chars`: the estimate prices one input token per byte, so the byte count is the
   quantity that matters). Oversized input → 413 before any reservation. The raw body is
   read in chunks after authentication and refused as soon as it exceeds
   6 × `max_input_bytes` + 16 KiB (JSON escaping can make one input byte six body bytes), so
   a missing or false `Content-Length` cannot make the gateway buffer an unbounded body.
2. **Reserve** (transaction 1): upsert and `SELECT … FOR UPDATE` the
   `(tenant, current period)` row. Then `INSERT` into `requests` with
   `ON CONFLICT (tenant_id, idempotency_key) DO NOTHING`. **This `INSERT` is the first
   statement that can reject or answer the request**: on conflict the transaction reads the
   stored row, rolls back, and the flow goes to Idempotency below, before any limit, budget,
   pricing or config check. (The one rejection that must run before the `INSERT`, an estimate
   that does not fit `bigint`, first looks the key up under the same lock.) Only after a
   successful `INSERT` come the limit and config checks (see "Budget limit consistency"). If
   the estimate doesn't fit, roll back (the inserted row goes with it) → 402
   `budget_exceeded`. Otherwise `reserved += estimate`. **COMMIT.**
3. **Call the provider** once, with a timeout and no transaction or pooled connection held.
4. **Settle** (transaction 2): lock the period row from the request's stored
   `budget_period`, then run the guarded transition.

Lock order is always period row → request row, in reserve, settle and the admin command.
"Current period" is the UTC month of PostgreSQL's `now()`, so processes with skewed clocks
still agree.

### Settlement failure and ambiguous commits
- Only the **settle transaction** is retried, at most 3 attempts with short backoff. The
  provider call is never repeated.
- A lost connection during `COMMIT` is treated as **unknown**, not as a rollback. Before each
  retry, the gateway reads back the request row (the authoritative state):
  - already terminal → no write. The gateway reports what the database shows.
  - still `reserved` → apply the guarded transition again.
- **Confirmed** settlement → normal response (200 for success).
- **Provider succeeded, settlement not confirmed** → 200 with the output, `request_id` and
  `cost.state = "unconfirmed"`.
- The same rule applies to the other outcomes: the HTTP status follows the provider outcome,
  and `cost.state = "unconfirmed"`.
- `unconfirmed` exists only in the API; it is never stored. In the ledger, either the
  committed reservation (counted as `reserved`) or the committed settlement remains, so the
  spend is always accounted for. The gateway never claims a settlement succeeded or failed
  without reading it back.

### What happens when…
| Case | Ledger | HTTP |
| --- | --- | --- |
| Provider succeeds | `settled`; reserved −= estimate, settled += actual | 200 |
| Provider failed, shown non-billable | `released`; reserved −= estimate | 502 `provider_error` |
| Timeout / unknown outcome | `unknown`; estimate moves reserved → uncertain. No automatic retry | 504 `outcome_unknown` + `request_id` |
| Settle not confirmed | Reservation or settlement stays, whichever committed | per outcome, `cost.state = "unconfirmed"` |
| Worker crashes after reserve | Row stays `reserved` and keeps counting (see Crash recovery) | — |
| Month boundary | Settles into the stored `budget_period` | normal |
| Oversized input | Nothing written, no provider call | 413 `input_too_large` |
| Ledger database down | Reserve fails, provider not called (fail closed); `/readyz` fails | 503 `ledger_unavailable` |
| Over budget | Nothing written, no provider call | 402 `budget_exceeded` |
| Configured limit ≠ stored limit | Nothing written, no provider call | 503 `budget_config_mismatch` |

### Crash recovery (designed, not built in R1)
A `reserved` row whose worker died stays `reserved`. It still counts against the budget, so
it is safe but inaccurate. **R1 has no recovery command and no code that moves a stale row.**
The design is an admin command that moves such rows `reserved → unknown`, which keeps the
amount counted. It would act only on rows older than the provider timeout plus a margin, and
only for `worker_id`s the operator has confirmed are no longer running, and it would use the
same lock order and guarded transition as settle. Stale reservations remain counted against
the tenant's budget. R1 does not provide a supported administrative recovery mechanism. Any
manual intervention requires a separately reviewed procedure that preserves ledger
invariants. Nothing releases `reserved` or `unknown` amounts automatically.

What R1 does implement is the guard that makes such a command safe: every transition is a
guarded update on `state = 'reserved'` under the period and request locks. If a worker that
was thought dead settles after the row has already left `reserved`, its settle changes no
counter, reads the row back and reports the state the database shows (the same mechanism as a
retried settle). The tests for this are listed under "How this is tested".

### Idempotency
- The `Idempotency-Key` header is optional, ≤ 128 characters, and unique per **tenant**. All
  applications of one tenant share one key namespace. Different tenants are independent.
- `payload_hash` is the SHA-256 of a canonical JSON of the **validated client request**,
  with API-defined defaults filled in (e.g. the v1 default `max_output_tokens`). Values
  derived from config, such as the tenant cap, are not included, so a config change does not
  change a request's identity. The payload itself is never stored.
- **Same key, same hash** → replay. No provider call and no new reservation. The response
  has the original `request_id`, `state`, model, created time and estimated / settled /
  uncertain cost, plus `replayed: true` and `output: null`. The status mirrors the original:
  `settled` → 200, `released` → 502, `unknown` → 504, still `reserved` → 409
  `request_in_progress`. A replay in a later month returns the original row; the key is not
  scoped to a period.
- **Same key, different hash** → 409 `idempotency_key_reused`, **in every state**, `reserved`
  included. The hash is compared before the state is looked at. The body carries no ledger
  fields.
- **Concurrent duplicates:** the unique constraint makes the second `INSERT` wait until the
  first commits (its reserve transaction is short and never waits for the provider). It then
  conflicts and becomes a replay: 409 `request_in_progress` while the first request is in its
  provider call, the mirrored status once it has finished. This holds even across a month
  boundary, where the two requests would lock different period rows.
- **Precedence.** Security and validation checks always run first and are not skipped for a
  key: authentication, content type, the header, body validation, the model allowlist and the
  input size limit. After them, **an existing key is answered before every cost, budget,
  pricing and config rejection** (402, 503 `budget_config_mismatch`, an estimate that does not
  fit `bigint`): a retry of an accepted request gets its replay or its 409 even if the budget
  is used up, the pricing changed, or the row is in an earlier period. Consequence: after an
  allowlist or input-limit change, a retry may get 403 or 413 although the original request
  ran and was billed.
- **Guarantee:** at most one gateway-initiated provider call per accepted
  `(tenant, idempotency key)`. It is not exactly-once: an `unknown` call may or may not have
  run at the provider. A request **without** a key has no duplicate protection.
- Over-budget and rejected requests store no row, so their key can be used again. Rows are
  kept indefinitely in R1.
- **Privacy limitation:** an unkeyed SHA-256 lets someone with database read access confirm
  a guessed prompt. That is acceptable for R1's `synthetic-only` data. Review keyed HMAC
  before accepting sensitive data.

### Database roles
- `llm_gateway_migrator` owns the schema.
- `llm_gateway_app` (runtime) has `SELECT` and `INSERT` on `requests` and `budget_periods`
  and `SELECT` on `api_keys`. **`UPDATE` is granted per column, only on the columns a
  transition changes**: on `budget_periods` the three counters; on `requests` `state`, the
  settled / uncertain / reported amounts, `usage_breach`, `cost_anomaly`, `error_code` and
  `finished_at`. A bug (or an attacker with the runtime credential) therefore cannot change a
  request's tenant, prices, estimate or period, or a period's limit. It has no `DELETE`,
  `TRUNCATE` or DDL.
- The create-key admin command connects as `llm_gateway_migrator` (the only role that may
  `INSERT` into `api_keys`; it checks the role on connect). No separate admin role exists. The
  crash-recovery command is not built yet, so it has no role assigned; deciding which role it
  uses is part of building it.

## Implementation notes (R1): ledger and over-bound usage

**Over-bound usage.** A provider `success` whose usage exceeds a bound is `unknown` (ADR
0001): no output, never `failed`, no retry, 504, `error_code = adapter_invalid_result`. The
reported token counts, the exceeded bound and the cost they imply are stored on the row, not
only in logs (logs rotate; they are not a financial record).
- **Booking:** `uncertain += max(estimate, reported cost)`, and `reserved -= estimate`. The
  reported cost is computed with the row's stored prices and the rounding rule above. If it
  exceeds the estimate, `cost_anomaly` is set. Reported usage is untrusted, but under-booking
  an unverified charge is the worse error, so the larger amount is held until reconciled.
- **Accepted consequence, by design:** a buggy or hostile adapter can make a tenant's counters
  exceed its limit (the overspend is real spend that was reported) and so block that tenant
  early. The limit's guarantee is the qualified one above.
- **Overflow (bigint):** a count that does not fit is stored as NULL, a cost that cannot be
  computed in bigint is NULL, and the breach is still recorded. Then the **estimate** is
  booked (the original reservation is preserved, never discarded) and `cost_anomaly` is set.
  The same applies if the reported cost fits but would overflow the `uncertain` counter.
- **Fail closed for the tenant:** a period holding an `unknown` row whose reported cost is
  NULL or larger than what was booked has unquantified spend. Reserve refuses every new
  request for that tenant and period (402 `budget_exceeded`, no provider call) until an
  operator reconciles; other tenants are unaffected, and the next month starts clean. A
  reported cost that fits and exceeds the limit blocks the tenant through the counters
  (available < 0).
- **Cannot be booked at all** (the counter itself would overflow, or the row is not in the
  state it should be): the transition is not written. The request stays `reserved`, counted,
  and the API reports `cost.state = "unconfirmed"`. Nothing is released.
- **Reconciliation (R3):** `SELECT … WHERE cost_anomaly` lists every row whose real charge may
  exceed what was booked; each is compared with the provider's own usage records by an
  operator. Automated reconciliation is not built.

**Cancellation.** `asyncio.CancelledError` is never swallowed.
- *During the provider call:* the reservation moves to `unknown` (`error_code = cancelled`;
  the provider may already have billed) by a separate task, awaited under `asyncio.shield`
  and a 5 s bound, then the cancellation continues. Because the write runs in its own task
  with its own pooled connection, a second cancellation of the request cannot interrupt it.
- *While settling* (the provider already answered): the settlement is shielded the same way
  and completes with its true outcome; recording `unknown` there would be wrong.
- *During reserve:* the provider is never called; a reservation that did commit stays
  `reserved` (counted) like any ambiguous reserve commit.
- All such tasks are held in a set on `app.state`, not a module global. The lifespan waits for
  them (default 10 s, `LLMGW_SHUTDOWN_DRAIN_SECONDS`) before closing the pool. A write that
  cannot finish (database gone, drain expired) leaves the row `reserved`: counted, never
  refunded, resolved by crash recovery.
- With plain uvicorn, a client disconnect on this non-streaming route does not by itself
  cancel the handler; cancellation here comes mainly from shutdown or an outer timeout. The
  tests cancel the request task directly. Behaviour on a real client disconnect is not tested.

**Lock order** is the period row, then the request row, in reserve, settle, release and
unknown. Reserve only inserts its own new request row, so it cannot deadlock against a
settle. A test holds the period lock in another session and proves a transition waits on
the period without yet holding its request row; a stress test runs reserve/settle/release/
unknown from two processes against one tenant and expects no deadlock and consistent counters.

**Pricing snapshot.** Everything a request is priced with is recorded on its row at
reservation time: `pricing_version`, both per-1k prices, the effective output cap and the
input byte count. Settlement calculations read those stored values, under the row lock, and
the `pricing_version` the API reports comes from the row too. Neither ever reads the current
configuration, so a config reload, a price change or a rolling deploy between reserve and
settle cannot re-price or relabel a request. The runtime role cannot `UPDATE` these columns
(column-level grants), and tests settle a row whose stored version differs from both the
configuration and the in-memory reservation.

**`/v1/usage`** reads one tenant (taken from the key) in one statement, so its numbers come
from one snapshot.

## Implementation notes (R1): idempotency

- **Migration `0004_idempotency`:** nullable `idempotency_key` and `payload_hash`;
  `CHECK` key ~ `^[!-~]{1,128}$` (printable ASCII, no spaces), hash ~ `^[0-9a-f]{64}$`, and
  both set or both NULL (stricter than "hash required when a key is set"); `UNIQUE (tenant_id,
  idempotency_key)`. No new grant: the runtime role's table-level `SELECT`/`INSERT` cover the
  columns and its per-column `UPDATE` list does not, so it cannot change them.
- **Reserve order:** period upsert and lock → `INSERT … ON CONFLICT DO NOTHING` → limit,
  unaccounted-usage and budget checks → counter update → `COMMIT`. A rejection rolls back the
  whole transaction, so a rejected request stores nothing and its key stays usable. Lock order
  is unchanged (period row → request row).
- **Duplicate read.** When `DO NOTHING` returns no row, the same transaction reads the stored
  row (a new statement, hence a new snapshot) and rolls back. This needs `READ COMMITTED`: the
  transaction asserts it (`transaction_isolation`) before the read and fails closed otherwise.
  If the read finds no row either, reserve fails closed (503 `ledger_unavailable`, no provider
  call, nothing written).
- **API of the ledger:** `reserve` never returns normally for an existing key. It raises
  `IdempotentReplay(record)` or `IdempotencyKeyReused`, so no caller can reach the provider by
  forgetting a check.
- **Replay response** comes only from the row: original `request_id`, `created_at`, model,
  effective cap, `pricing_version`, `budget_period` and amounts; `outcome` is `succeeded` /
  `failed` / `unknown` / `in_progress`; `output` and `usage` are null; `replayed` is true. The
  key and the hash are never logged.
- **Known limits:** a `reserved` row whose original request was `unconfirmed` or whose reserve
  commit was ambiguous answers 409 `request_in_progress` until an operator resolves it
  (crash recovery, not built yet). An unkeyed request has no protection.

## Implementation notes (R1): bounded database waits

- **Why.** Until this change nothing bounded a lock or statement wait on the runtime role: the
  pool timeout covers only the wait for a free connection. With a tenant's period row held by
  another session, `reserve` had no configured bound (before the change `lock_timeout` and
  `statement_timeout` were both 0 on the runtime connections). In the pre-fix reproduction one
  blocked statement was observed for approximately 6.36 s with no provider call, and the request
  completed 29 ms after the holder rolled back. That is a finite observation: it shows no bound
  within that window, not an infinite wait. "Fail closed" was demonstrated for a database that
  is down, not one that hangs.
- **Mechanism.** The runtime pool's connection startup options carry
  `-c lock_timeout=<ms> -c statement_timeout=<ms>`, so they apply to every connection the pool
  creates, including replacements, and to every statement (auth, reserve, settle, read-back,
  usage). No ledger SQL, transaction boundary, retry count or exception mapping changed. Defaults
  2000 ms and 10000 ms (`LLMGW_DB_LOCK_TIMEOUT_MS`, `LLMGW_DB_STATEMENT_TIMEOUT_MS`); the second
  must exceed the first. No database role setting or migration was used: a role-level setting
  would also apply to every other session of that role (operator sessions included) and would
  have to be repeated wherever the database is provisioned, whereas startup options travel with
  the pool. Migrations keep their own 5 s lock timeout.
- **Why the existing error handling is enough.** A timeout is an error on one statement, and the
  two cases stay distinct:
  - *Before `COMMIT` is sent* (any of the reserve's earlier statements): the transaction cannot
    have committed. It is rolled back and surfaces as `LedgerUnavailable(commit_ambiguous=False)`:
    503, no provider call, nothing written.
  - *While `COMMIT` is being processed*: the outcome is not assumed. The flag is set immediately
    before `commit()`, so any error there is `commit_ambiguous=True`: 503, no provider call, and a
    `reserved` row may exist. Whether a timeout can actually fire during `COMMIT` was not tested;
    the handling is the existing conservative one and is untouched.
  Settle already treats every database error the same way: read the row back before the next
  attempt, report `unconfirmed` after the third. `unconfirmed` is the API's answer; the durable
  row may be `reserved` or already settled, and only the database says which.
- **What is bounded and what is not.** Each lock wait and each statement is bounded; the request
  is not. Sequential statements (reserve about six, settle five plus `COMMIT`), pool acquisition
  (up to `LLMGW_DB_POOL_TIMEOUT_SECONDS` each), up to three settle attempts with read-backs and
  backoff, connection rollback on return, and a network stall (not covered by either setting)
  all add to the total. Plain reads such as the auth lookup, read-back and usage do not wait on
  row locks but can wait on a conflicting table-level lock (DDL); that case was reasoned about
  and not tested.
- **Accepted trade-off (settlement).** Settle uses the same two bounds as everything else, by
  decision: a separate, longer settlement policy would add configuration inside the financial
  path without evidence that the common defaults are insufficient. Consequence: if the period
  row stays locked through all three attempts (about 3 x the lock timeout plus pool waits and
  backoff), a call that succeeded at the provider is reported `unconfirmed`; the row stays
  `reserved` and counted, and a same-key retry answers 409 `request_in_progress`. R1 has no
  recovery tool for this. Longer timeouts shrink the window and cannot remove it. If shutdown
  interrupts a settlement, the row stays as the database holds it: that is not evidence that the
  settlement did not commit.
- **Cross-tenant effect.** Unchanged in kind. Each individual lock wait is now bounded: when the
  lock timeout fires, the statement fails, error handling runs and the transaction is rolled
  back, after which the connection can return to the pool (that cleanup is itself not bounded
  by these settings). That does not make the pool safe under sustained contention: while a
  tenant keeps sending requests that block, connections can stay occupied and other tenants'
  authentication can wait or fail. Nothing here is a per-tenant limit.
- **Unverified.** Whether an external connection pooler accepts startup options.

## Alternatives considered
| Option | Why not |
| --- | --- |
| Book only the estimate for over-bound usage and reconcile the excess later | Leaves real, reported spend outside every counter; the tenant could keep spending |
| One transaction around the provider call | Holds a connection and a row lock for seconds; a slow provider exhausts the pool and blocks the tenant |
| `SERIALIZABLE` + retry instead of a row lock | Correct, but retries under contention are noisier and harder to reason about than one `FOR UPDATE` row per tenant |
| `SUM()` over `requests` at reserve time | Still needs a lock, and grows with history; counters + invariant test are cheaper |
| Store responses for replay | Requires storing response content, which R1 does not do |
| Automatically release stale or `unknown` reservations | The provider may have billed; refunding hides spend and allows overspend |
| Overwrite the stored limit with the latest config | Two processes with different config would flip the limit back and forth |
| Float or `numeric` dollars | Floats round; integer micro-USD is simpler and exact for these prices |

## Consequences
- Good: admission is serialized per tenant on one short lock, so it cannot overspend while
  usage stays within the estimate. Tenants don't block each other.
- Good: every committed reservation stays accounted for. Ambiguous spend is visible as
  `uncertain`, never refunded silently.
- Bad / trade-off: an `unknown` or `unconfirmed` call cannot return its output on replay. The
  client sees only the outcome and cost. A new key may mean paying twice.
- Bad / trade-off: byte-length estimates over-reserve, so tenants near their limit are
  rejected early. Stale reservations need an operator.
- Bad / trade-off: changing a budget mid-period means rejected requests until the next
  period.
- Bad / trade-off: over-bound usage from a buggy adapter can push a tenant's counters past
  its limit and block it early, until the period ends or an operator reconciles. Chosen on
  purpose over under-booking.
- Bad / trade-off: a request cancelled during the provider call is recorded `unknown` (it may
  have billed), so its estimate stays charged as uncertain even if the provider never ran.
- Bad / trade-off: the reserve rejects with 402 (not a distinct code) when a period has
  unquantified over-bound spend. Operators tell the cases apart by the `reserve_rejected`
  log event.
- Follow-up work: per-provider estimates (R2), reconciliation of `unknown` rows (R3), HMAC
  before sensitive data, key expiry (backlog).

## How this is tested
All of these run on real PostgreSQL 17 and **fail, not skip**, if it is unreachable. The
counter invariant (each counter = sum of its rows) is checked after every test.
- **Budget:** under budget → settled. Over budget → 402, no row, no provider call. Settle
  releases the difference.
- **Provider outcomes:** `failed` → released. `unknown` / timeout → uncertain kept, provider
  called once.
- **Fail closed:** ledger down → 503, provider spy shows zero calls. Oversized input → 413,
  no row.
- **Month boundary:** a reservation settles into its original period. A replay in the next
  month returns the original row and reserves nothing new.
- **Settlement:** the same settle run twice, and run concurrently on independent
  connections, moves counters once.
- **Fault injection in the DB layer** (no real network interruption):
  - failure during settle;
  - "connection lost at COMMIT" after a real commit and after a real rollback.
  - In each case: correct read-back, no double counting, and `unconfirmed` when read-back is
    impossible.
- **Budget config:** two gateway processes with different limits for the same tenant → the
  second gets 503 `budget_config_mismatch`; the stored limit is unchanged.
- **Late and repeated settlement (the guard recovery would rely on):** the same settle run in
  two processes moves the counters once; a settle racing an `unknown` transition on the same
  `reserved` row ends in exactly one final state, both processes report the state the
  database holds, and the counters stay consistent (three rounds); a settle whose commit was
  lost is read back and counted once.
- **Not tested:** crash recovery itself. There is no recovery command, so no test moves a stale
  `reserved` row to `unknown` and then lets the original worker settle late. Only the guard
  above is tested.
- **Idempotency:**
  - replay returns the original id, state and cost, with no provider call;
  - a different payload → 409;
  - two concurrent duplicates on independent connections → one provider call;
  - the same key used by two different tenants → two independent requests.
- **Concurrency:** at least two gateway processes, 50 parallel requests for a tenant whose
  budget covers about 10 → reserved + settled + uncertain ≤ limit, while a second tenant
  succeeds.
- **Roles:** the runtime role cannot `DELETE`, `TRUNCATE` or alter tables, and can `UPDATE`
  only the listed columns (checked with `has_column_privilege`, plus real refused statements).
- **Database timeouts:** the settings are present on first, additional and replacement
  pool connections and survive a timeout; a held period lock gives SQLSTATE 55P03 (and a
  `pg_sleep` gives 57014, independently) followed by a clean, reusable connection; through a
  real gateway process a blocked reserve is 503 `ledger_unavailable` with zero provider calls, no
  row and unchanged counters, and recovers (with an idempotent replay and still one provider
  call) after the blocker is rolled back; a settle blocked through all three attempts (PostgreSQL
  shows three blocked transactions) is `unconfirmed` with the row `reserved`, the counters
  holding the estimate, one provider call, and a 409 `request_in_progress` replay; and, against
  a live server, a database URL asking for `lock_timeout=0`, `statement_timeout=0` and
  `work_mem=8MB` ends with the gateway's 1000 / 5000 ms in force and `work_mem` still 8MB.
  *One-time manual check during implementation, not part of the suite:* with the pool options
  removed, five of the six integration tests that existed then failed; with the gateway's
  options placed before the URL's instead of after, the precedence test failed (the server
  reported 0 / 0).
- **Ledger and over-bound usage:** over-bound counts stored on the row and booked as
  `max(estimate, reported)`; bigint overflow of counts, costs and counters; cancellation during
  the call, during settle and during reserve, including a second cancel and a failed write;
  lock order proven with a held period lock; concurrent settle and a settle/unknown race from
  two processes; reserve/settle cycles from two processes; body cap enforced while reading
  (chunked, no or false `Content-Length`); the byte limit (not characters) for `input`.

Unit tests (no DB): estimate rounding, Decimal → micro-USD conversion and range checks,
canonical payload hashing with defaults, and a property test that mock usage is always ≤ the
estimate.
