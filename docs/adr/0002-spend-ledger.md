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
  `budget_period`, `state`, `estimated_micro_usd`, `settled_micro_usd`, `input_tokens`,
  `output_tokens`, `cost_anomaly` (bool), `worker_id`, `idempotency_key`, `payload_hash`,
  `error_code`, `created_at`, `finished_at`.
  - `FK (tenant_id, budget_period) → budget_periods`.
  - `UNIQUE (tenant_id, idempotency_key)`; NULL keys don't conflict.
  - `CHECK state IN ('reserved','settled','released','unknown')`.
  - All money and token columns `CHECK (≥ 0)`.
  - Per-state `CHECK`s: `settled` requires `settled_micro_usd` and `finished_at`;
    `reserved` requires both to be NULL.
  - Key length ≤ 128. `payload_hash` is 64 hex characters and is required when a key is
    set.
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
| `unknown` | Outcome ambiguous; may have been billed | `uncertain` (estimate) | only by an operator after checking provider records (not in R1) |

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
- Cost = ⌈tokens × price_per_1k ÷ 1000⌉ per component, in integer arithmetic.
- **R1 (mock):** the mock's token accounting is defined so that input tokens ≤ byte length
  and output tokens ≤ cap. Actual cost therefore can never exceed the reservation, and a
  test enforces this.
- **Not a universal bound.** Real providers add message and format overhead, use their own
  tokenizers, and have their own billing rules. R2 revisits the estimate per provider.
- **If actual cost exceeds the reservation anyway**, settle records the true cost, sets
  `cost_anomaly = true` and logs it. The counters then reflect real spend, which can exceed
  the limit. Every further request is rejected because nothing fits.

**Guarantee, qualified:** admission never lets reserved + settled + uncertain exceed the
limit, **provided actual usage stays within the estimate**. This holds by construction in
R1. With real providers, any overspend is limited to the estimation error of requests
already in flight. It is flagged, and no new request is admitted after it.

### Flow
1. **Validate** (no DB writes): auth, model allowlist, `max_input_chars`, output cap.
   Oversized input → 413 before any reservation.
2. **Reserve** (transaction 1): upsert and `SELECT … FOR UPDATE` the
   `(tenant, current period)` row, then check the limit (see "Budget limit consistency").
   `INSERT` into `requests` with `ON CONFLICT (tenant_id, idempotency_key) DO NOTHING`.
   On conflict, roll back and go to Idempotency below. If the estimate doesn't fit, roll back
   → 402 `budget_exceeded`. Otherwise `reserved += estimate`. **COMMIT.**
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

### Crash recovery (manual in R1)
A `reserved` row whose worker died stays `reserved`. It still counts against the budget, so
it is safe but inaccurate. An admin command moves such rows `reserved → unknown`, which
keeps the amount counted. It does this only for rows older than the provider timeout plus a
margin, and only for `worker_id`s the operator has confirmed are no longer running. The
command uses the same lock order and guarded transition as settle. If a worker were in fact
still alive, its later settle finds `state ≠ 'reserved'`, changes nothing, and reports
`unconfirmed`. Nothing releases `reserved` or `unknown` amounts automatically.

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
- **Same key, different hash** → 409 `idempotency_key_reused`.
- **Concurrent duplicates:** the unique constraint makes the second `INSERT` wait until the
  first commits. It then conflicts and becomes a replay. This holds even across a month
  boundary, where the two requests would lock different period rows.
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
- `llm_gateway_app` (runtime) has `SELECT/INSERT/UPDATE` on `requests` and `budget_periods`
  and `SELECT` on `api_keys`. It has no `DELETE` and no DDL.
- `llm_gateway_admin` is used by the key and crash-recovery admin commands.

## Alternatives considered
| Option | Why not |
| --- | --- |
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
- **Crash recovery:** stale `reserved` rows → `unknown`, amounts stay counted, nothing
  released. A late settle after that changes nothing.
- **Idempotency:**
  - replay returns the original id, state and cost, with no provider call;
  - a different payload → 409;
  - two concurrent duplicates on independent connections → one provider call;
  - the same key used by two different tenants → two independent requests.
- **Concurrency:** at least two gateway processes, 50 parallel requests for a tenant whose
  budget covers about 10 → reserved + settled + uncertain ≤ limit, while a second tenant
  succeeds.
- **Roles:** the runtime role cannot `DELETE` or alter tables.

Unit tests (no DB): estimate rounding, Decimal → micro-USD conversion and range checks,
canonical payload hashing with defaults, and a property test that mock usage is always ≤ the
estimate.
