# llm-gateway

`llm-gateway` is an independent, reusable gateway that sits between applications and large
language model (LLM) providers. An application calls it over plain HTTP with its own API key.
The gateway works out which tenant the key belongs to, checks which models that tenant may use
and whether the tenant has budget left, calls the model provider, and records the cost
in a PostgreSQL ledger. It contains no logic specific to any one application, and the provider
sits behind a small interface.

> **Status: release R1.** R1 runs **locally** with a deterministic **mock
> provider**. No real model provider has ever been called, no cloud deployment exists, and no
> Azure credentials are needed or used. Costs are fake prices chosen for testing. This is not
> described or tested as production-ready. See [Known limitations](#known-limitations).

| Implemented in R1 | Not implemented |
| --- | --- |
| Versioned HTTP API: `POST /v1/generate`, `GET /v1/usage`, `/healthz`, `/readyz` | A real model provider (planned for a later release) |
| FastAPI-generated OpenAPI schema and documentation pages | Cloud or Kubernetes deployment |
| Per-application API keys (Argon2id hashes), tenant derived server-side | Rate limiting (the `requests_per_minute` setting is validated, not enforced) |
| Per-tenant model allowlists and monthly budgets from config files | A key revocation tool or workflow, and key expiry (the database and authentication support a revoked state) |
| PostgreSQL ledger: reserve, provider call, settle, in integer micro-USD | A supported administrative recovery mechanism for reservations left in `reserved` |
| Tenant-scoped idempotency keys | Streaming, response caching |
| Deterministic mock provider (success, failure, timeout, unknown outcome) | |
| Docker image and Docker Compose stack, GitHub Actions CI | |
| Two example consumers (Python and Node.js) | |

"Implemented" is not the same as "tested". What the automated tests do and do not cover is
described under [Testing and verification](#testing-and-verification). For example, the
`/openapi.json` schema is exercised by the tests (the route sweep that checks every `/v1`
route requires authentication reads it), but the `/docs` and `/redoc` pages are not tested, and
the Compose stack is checked by hand, not by the test suite.

## Architecture

```mermaid
flowchart LR
    subgraph CLIENTS["Independent applications"]
        PY["Python<br/>Retail tenant"]
        JS["Node.js<br/>Document tenant"]
    end
    subgraph LOCAL["Local Docker Compose"]
        GW["FastAPI gateway<br/>API key authentication<br/>Tenant policies<br/>Idempotency and orchestration<br/>Embedded mock provider"]
        DB[("PostgreSQL<br/>API keys and budgets<br/>Financial request ledger<br/>Integer micro-USD")]
        GW -->|"Reserve and settle"| DB
    end
    PY -->|"HTTP"| GW
    JS -->|"HTTP"| GW
    classDef clients fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    classDef gateway fill:#eff6ff,stroke:#2563eb,color:#172554
    classDef ledger fill:#dcfce7,stroke:#15803d,color:#14532d
    class PY,JS clients
    class GW gateway
    class DB ledger
```

### Financial request lifecycle

```mermaid
flowchart LR
    A["01 RESERVE<br/>Atomic transaction<br/>Commit budget reservation"] --> B["02 CALL<br/>Provider invoked once<br/>No open DB transaction"]
    B --> C["03 SETTLE<br/>New atomic transaction<br/>Original budget period"]
    classDef money fill:#dcfce7,stroke:#15803d,color:#14532d
    classDef providerStep fill:#eff6ff,stroke:#2563eb,color:#172554
    class A,C money
    class B providerStep
```

The diagram depicts the successful request path; rejected requests and idempotent replays do not invoke the provider. Unknown outcomes retain budget exposure.

**The flow for one `POST /v1/generate` request**

1. **Authenticate.** The key identifies an application, and the application belongs to exactly
   one tenant in the configuration. The tenant is never read from the request. A `tenant_id`
   field in the body is rejected with 422.
2. **Check** the model against the tenant's allowlist and the input against the tenant's size
   limit.
3. **Reserve.** In one short database transaction the gateway locks the tenant's budget row for
   the current UTC month, inserts the request row (the idempotency key's unique constraint is
   enforced here), checks that the worst-case cost fits in the remaining budget, adds it to
   `reserved`, and **commits**.
4. **Call the provider.** **No database transaction is open and no pooled connection is held
   during this step.** The provider is called at most once and never retried.
5. **Settle.** A new transaction records the real cost, or keeps the reservation as
   `uncertain` if the outcome is unknown. A reservation settles into the budget period it was
   made in, even across a month boundary. Only this transaction is retried (up to 3 attempts,
   reading the stored row back first); the provider is never called again.

**When the database misbehaves.** Four cases are different and are kept apart:

| Case | What the gateway knows | Response | Provider called? |
| --- | --- | --- | --- |
| Reserve **fails before any commit is attempted** (database unreachable, budget exceeded, and so on) | Nothing was committed | 503 `ledger_unavailable`, or 402 and the other documented rejections | No |
| Reserve **commit is ambiguous** (the connection fails while committing) | Unknown whether the reservation was stored | 503 `ledger_unavailable` | No |
| Provider has executed, but the settlement **cannot be confirmed** | The ledger holds either the original reservation, still counted against the budget, or the completed settlement (settled, released or unknown). The gateway could not confirm which | The provider's outcome with `cost.state` `unconfirmed` (for a success, 200 with the output) | Already called once, never again |
| Settlement **confirmed** | The stored row | Normal response with `settled`, `released` or `unknown` | Called once |

No case refunds a reservation on a guess. Once a reservation is committed, its exposure stays in
the ledger as reserved, uncertain or settled, and the provider is never called a second time.

**Database roles.** The local PostgreSQL bootstrap script creates two login roles, neither of
which is a superuser or has CREATEDB, CREATEROLE, BYPASSRLS or REPLICATION:

| Role | Used by | Privileges |
| --- | --- | --- |
| `llm_gateway_app` | The running gateway | Connect, schema usage, `SELECT` on `api_keys`, `SELECT` and `INSERT` on `budget_periods` and `requests`, and `UPDATE` only on the specific columns a state transition changes. No `DELETE`, `TRUNCATE` or DDL. It cannot create or change API keys, tenants, prices, estimates or budget limits. |
| `llm_gateway_migrator` | Alembic migrations and the key-creation tool | Owns the `llm_gateway` schema. The only role that can insert API keys. |

The container's built-in `postgres` superuser is used only to create these roles the first time
the database volume is initialised.

Design details: [`docs/adr/`](docs/adr/) (architecture, spend ledger, API key authentication).

## Run locally

Everything below runs on your own machine. The gateway and PostgreSQL ports are published on
`127.0.0.1` only.

**Prerequisites:** Docker with Compose, Python 3.12, `curl`. Node.js 24 is needed only for the
Node example. The commands are written for **Bash** on Linux or WSL, and run from the
repository root. If your login shell is another one (zsh, for example), start `bash` first.

> **Credentials.** `scripts/dev-env.sh` generates random local database passwords into `.env`,
> which is excluded from Git and from the Docker build context. Never commit `.env`, an API
> key or a database URL. API keys are shown once, when created, and only a hash is stored.

1. **Install the Python environment** (the key-creation tool and the tests use it):

   ```
   python3 -m venv .venv
   .venv/bin/pip install -c constraints.txt -e ".[dev]"
   ```

2. **Create `.env`** once. It refuses to overwrite an existing file:

   ```
   scripts/dev-env.sh
   ```

3. **Build and start** PostgreSQL, the one-shot migration job and the gateway:

   ```
   docker compose up -d --build
   ```

   The `migrate` service runs `alembic upgrade head` as the migration role, and the gateway
   starts only after it has completed successfully. The first start also creates the two
   database roles.

4. **Check readiness.** The default host port is **18080**. To use another one, set
   `LLMGW_GATEWAY_PORT` in `.env` (the container always listens on 8080 internally).

   ```
   docker compose ps
   curl -sS -w '\nHTTP %{http_code}\n' http://127.0.0.1:18080/healthz
   curl -sS -w '\nHTTP %{http_code}\n' http://127.0.0.1:18080/readyz
   ```

   `/healthz` only says the process is up. `/readyz` returns 200 when the configuration is
   loaded and the database answers, and 503 otherwise.

5. **Create an API key and capture it directly into a shell variable.** The tenants and
   applications come from `config/tenants/` (`product-description-example` belongs to
   `demo-retail`, `document-summary-example` to `demo-docs`). The command below creates the key
   and stores it in `LLMGW_API_KEY` without displaying it or asking you to copy it by hand:

   ```bash
   set +x
   unset LLMGW_API_KEY

   if LLMGW_API_KEY="$(
     set -o pipefail
     set -a; . ./.env; set +a
     export LLMGW_MIGRATION_DATABASE_URL="postgresql://llm_gateway_migrator:${LLMGW_MIGRATOR_PASSWORD}@127.0.0.1:${LLMGW_POSTGRES_PORT}/llm_gateway"
     .venv/bin/python -m llm_gateway.admin create-key \
       --app-id product-description-example | grep '^lgw_'
   )" && [[ $LLMGW_API_KEY =~ ^lgw_[a-z2-7]{16}_[A-Za-z0-9_-]{43}$ ]]; then
     echo format-ok
   else
     unset LLMGW_API_KEY
     echo "Key creation or capture failed; do not continue."
   fi
   ```

   What this does:
   - `set +x` turns shell tracing off, so no command that handles a credential is echoed.
   - `unset LLMGW_API_KEY` first clears any earlier value, so a variable left over from an
     earlier session cannot carry its export attribute into this one.
   - The database passwords from `.env` are loaded and exported only inside the `$( … )`
     subshell, so they do not remain in your interactive shell's variables or history. They
     are present in the environment of that subshell and of the key-creation process it
     starts, which is how the tool receives them.
   - The tool prints the key once, on standard output. The `$( … )` captures it straight into
     the variable, so it is never displayed or pasted. The tool's informational message goes to
     standard error and may still appear; it names the application and tenant, not the key.
   - `grep '^lgw_'` keeps only the key line, and the pattern test checks its format. On
     success the command prints `format-ok`.
   - The variable is deliberately **not exported**: it exists only in this shell, and no
     program you start inherits it. The curl commands below do not need it exported.
   - The key cannot be shown again. If it is lost, create another one.
   - If creation or validation fails, the variable is unset and the command says so. **Do not
     continue with API requests.** A failed capture can still leave a created key in the
     database, for example if the key was stored but the output was not captured or did not
     match the format. R1 has no revocation tool, so such a key stays valid.

   To create a key for the second example application, run the same command with
   `--app-id document-summary-example`. That variant was run successfully by hand, producing a
   key that passed the format check and worked for authenticated requests from the Node.js
   example. The `pipefail` and failure-handling lines are safeguards added to the documented
   command; they have not been exercised separately.

6. **Create an idempotency key** once, and keep it in a variable. The `Idempotency-Key` header
   is optional under the API contract, but strongly recommended: without it a retry is a new,
   separately billed request. A UUID is a good key. Generate it **once**, because a different
   key means a different request:

   ```
   IDEMPOTENCY_KEY=$(python3 -c 'import uuid; print(uuid.uuid4())')
   ```

7. **Look at the tenant's usage before** the first request. The tenant comes from the key, so
   you only ever see your own:

   ```
   printf 'Authorization: Bearer %s\n' "$LLMGW_API_KEY" |
     curl -sS -w '\nHTTP %{http_code}\n' -H @- http://127.0.0.1:18080/v1/usage
   ```

   The totals are **cumulative for the current UTC month** and include every earlier request of
   that tenant, so compare values before and after rather than expecting particular numbers.
   On a database with no earlier spend for this tenant, the budget fields are `null` because the
   period has no ledger record yet.

8. **Make an authenticated request**, reusing the variable from step 6:

   ```
   printf 'Authorization: Bearer %s\nIdempotency-Key: %s\n' \
     "$LLMGW_API_KEY" "$IDEMPOTENCY_KEY" |
     curl -sS -w '\nHTTP %{http_code}\n' -H @- -H 'Content-Type: application/json' \
       -d '{"model": "mock-small", "input": "Describe a blue ceramic mug.", "max_output_tokens": 100}' \
       http://127.0.0.1:18080/v1/generate
   ```

   The response carries `output` (pseudo-words from the mock provider, not real text), `usage`,
   and a `cost` object with the estimated and settled cost in integer micro-USD (1 USD =
   1,000,000). Run the usage command from step 7 again: `settled_micro_usd` and the
   `requests.settled` count should each have increased, by the settled cost and by one.

9. **Replay the same request.** Run the command from step 8 again, unchanged. Do **not** run
   step 6 again. Same key and same payload, after the first request has settled, returns the
    stored record with `replayed: true` and `output: null`. The provider is not called again
    and nothing more is charged. Run the usage command once more: the totals should be
    unchanged from after step 8. (The same key with a different body is rejected with 409
    `idempotency_key_reused`.)

10. **Clean up the credentials** when you are done:

    ```
    unset LLMGW_API_KEY IDEMPOTENCY_KEY
    ```

    The two example consumers read `LLMGW_API_KEY` from their environment. To run one, you
    must `export LLMGW_API_KEY` first (which lets programs you start inherit it), and unset it
    afterwards. Their READMEs describe the setup.

11. **Stop** the stack. The database volume, which holds the ledger and every stored API key, is
    kept:

    ```
    docker compose down
    ```

    **Warning: `docker compose down -v` is destructive.** It deletes the database volume and
    with it the whole ledger and every stored API key, and it cannot be undone. It is not
    needed for normal operation or for repeating the examples, and it should not be used to
    make usage totals look fresh.

**How the credential is handled in the curl commands.** `printf` is a Bash builtin, and curl
reads the header from standard input (`-H @-`). So the expanded key is not part of curl's (or
any other external program's) command-line arguments, and your shell history records the
command text with `$LLMGW_API_KEY`, not its value. This does not remove every possible
exposure: the key is held in your shell's memory and is sent over plain HTTP to the loopback
address. Anything that can read your shell's memory can still see it.

The mock provider always succeeds in this Compose stack. Its failure, timeout and
unknown-outcome behaviours are selected by a setting that `compose.yaml` does not pass through,
so they are exercised by the automated tests instead.

## Example consumers

Two small applications use only the public HTTP API. They share no code with the gateway, have
their own tenant and their own API key, and need no packages beyond the language's standard
library or built-ins. The API call itself is small; most of each file is defensive handling of
every documented status.

- **[`examples/product-description/`](examples/product-description/README.md)**: Python 3
  standard library only. Tenant `demo-retail`.
- **[`examples/document-summary/`](examples/document-summary/README.md)**: Node.js 24 with
  built-in `fetch` and no npm packages. Tenant `demo-docs`, with a smaller budget and one
  model.

Together they show that clients in two different languages can use the same HTTP contract, and
that each tenant's ledger moves only for its own requests. Only these two languages have been
used; compatibility with other clients is not claimed. The "expected output" tables in their
READMEs are summaries of real runs against the local mock, not verbatim transcripts. The error
paths that need a failing provider, an exhausted budget or a database outage (502, 504, 402,
503, 409 in progress) were not exercised through these clients against the gateway.

For writing your own client, see [`docs/integration.md`](docs/integration.md).

## Testing and verification

**Test collection** at the current baseline: **776 tests**, of which **484 are unit tests**
and **292 are integration tests** (`pytest --collect-only`). The concurrency tests are a subset
of the integration tests.

**What the tests run against**
- The integration tests use a real PostgreSQL 17. They **fail, they do not skip**, when the
  database is unavailable. This behaviour has its own test, and CI fails on any skipped test.
- Ledger, idempotency and concurrency tests use independent database connections. The
  multi-process tests start separate OS processes:
  `tests/integration/test_budget_stress.py` (2 tests), `test_idempotency_processes.py` (4) and
  `test_ledger_concurrency.py` (12 collected, some of which test the test harness itself).
- Nothing here has been run against a real model provider.

**Results**

| Run | Where | Result |
| --- | --- | --- |
| Pull request #4, run `46314565912` (commit `95af61f`) | GitHub Actions | `static`, `test` and `image-scan` passed. `776 passed, 1 warning in 90.92s`; gate `tests=776 passed=776 failed=0 errors=0 skipped=0`; Trivy reported 0 for the Debian 13.8 layer |
| Push to `main`, run `46314961132` (commit `d57e1fc`) | GitHub Actions | `static`, `test` and `image-scan` passed. `776 passed, 1 warning in 69.62s`; gate `tests=776 passed=776 failed=0 errors=0 skipped=0`; Trivy reported 0 for the Debian 13.8 layer |
| Push to `main`, [run 46399629747](https://github.com/Amin-Azad/cloud-native-llm-gateway/actions/runs/46399629747) (release commit `409417d`) | GitHub Actions | `static`, `test` and `image-scan` passed. `776 passed, 1 warning in 81.80s`; gate `tests=776 passed=776 failed=0 errors=0 skipped=0` |

**Manual end-to-end check (local mock provider only).** The curl flow above and both example
consumers were run by hand against the Compose stack. Requests settled below their estimates;
repeating a request with the same idempotency key returned the original request id with
`replayed: true`, `output: null` and no additional charge; each example consumer exited 0; one
tenant's usage was unchanged by the other's requests; and reserved and uncertain amounts ended at
zero. This is a mock-provider workload on one machine. It is not evidence about a real provider
or about availability isolation.

The one warning is a deprecation notice from the Starlette test client about using `httpx`; it
concerns the tests only, not the gateway.

**What specific tests demonstrate**
- **Budget enforcement under concurrency**, `test_budget_stress.py`: two real gateway processes
  receive 50 requests for a tenant whose budget fits exactly 10 reservations. They are queued
  behind a held database lock and released together, so they genuinely race. The test asserts
  10 responses of 200 and 40 of 402, exactly 10 provider calls for that tenant, one ledger row
  per accepted request, no row for any refused one, and that the budget counters match the
  rows. A sampler on its own connection checks that reserved plus settled plus uncertain never
  exceeds the limit in any committed snapshot it reads. A second tenant's 10 requests are
  answered 200 and settled while the first tenant's accepted calls are still held in the
  provider. The test uses a test-only provider and mock prices, and bounded usage only.
- **Duplicate requests**: the same idempotency key sent concurrently, including from two
  processes, results in one provider call. The same key with a different payload is rejected
  with 409.
- **Settlement counted once**: running the same settlement twice, or from two processes at
  once, moves the counters once. A settle that races an "unknown" outcome ends in exactly one
  final state.
- **Fail closed before the provider call**: with the database down or an ambiguous reservation
  commit, the answer is 503 and the provider is not called. A settlement whose commit was lost
  is read back and counted once, and one that cannot be confirmed keeps the reservation and is
  never a refund.

**What the stress test does not prove.** It does not measure throughput or scalability. It
covers usage that stays within the reservation bound. It does not show that a stalled tenant
cannot delay other tenants (see the limitations), and it does not cover a real provider.

**Continuous integration** (`.github/workflows/ci.yml`, described in [`docs/ci.md`](docs/ci.md)):
- `static`: `ruff check .`, plus a syntax check of both example consumers.
- `test`: PostgreSQL 17 started by the job with random, masked, per-run credentials, then the
  full suite, then a JUnit gate.
- `image-scan`: builds the Docker image (not pushed) and scans it with Trivy.
- **JUnit gate.** It fails on a missing or unparseable result file, an empty run, any skipped
  (including xfail), failed or errored test, or a test count that disagrees with the cases in
  the file. It also requires a minimum number of passing tests (`--min-tests`, a required
  argument set by hand in the workflow, currently 776). Deleting tests fails CI when the
  passing count falls below that configured minimum. The floor is a tripwire, not proof that
  every intended test ran: replacing a test with a trivial one still passes, and the number has
  to be raised by hand when tests are added.
- **Trivy scope.** The scan covers known vulnerabilities (`--scanners vuln`) of severity HIGH
  and CRITICAL, **fixable ones only** (`--ignore-unfixed`), in the operating-system and Python
  packages of the built image. It does not scan for secrets or misconfiguration. A clean result
  means no known fixable HIGH or CRITICAL finding in the vulnerability database at that time,
  not that the image has no vulnerabilities. The result can change without any code change.

**Run the tests yourself.** With the Compose PostgreSQL running (`docker compose up -d
postgres`) and `.env` created:

```
.venv/bin/ruff check .
.venv/bin/pytest -q -rs
```

The full suite takes a few minutes locally.

## Security and financial correctness

Each statement below is backed by automated tests in this repository, except where marked
**(configuration)**, meaning it is shown by the configuration files and was not separately
tested, or **(code review)**, meaning it was confirmed by reading the code and is not covered by
a dedicated test.

- **The tenant is derived server-side.** It comes only from the authenticated application's
  key. A client-supplied tenant id is rejected, not ignored. An application moved to another
  tenant in config invalidates its old keys.
- **Tenant isolation.** `GET /v1/usage` returns only the caller's tenant. One tenant's budget
  does not block another's in the tested workloads.
- **Keys.** Random 80-bit key id and 256-bit secret, stored only as an Argon2id hash. Every
  credential failure returns the same 401. Timing differences between "unknown key" and "wrong
  secret" are reduced, not eliminated.
- **Budget reservations and settlements are atomic.** Each state transition and its counter
  update happen in one transaction, guarded on the request still being `reserved`.
- **Money is integer micro-USD** (1 USD = 1,000,000), with round-up integer arithmetic. No
  floating point in the ledger path (code review). The pricing version and prices are stored on each request.
- **Idempotency is tenant-scoped** and enforced by a database unique constraint on
  `(tenant_id, idempotency_key)`. Concurrent duplicates do not call the provider twice. The
  guarantee is at most one gateway-initiated provider call per tenant and key; it is not
  exactly-once execution, and a request without a key has no duplicate protection.
- **Unknown provider outcomes keep their reservation.** An unknown outcome is held as
  `uncertain` and never refunded automatically. The gateway never retries a provider call.
  Only a failure the provider adapter can show to be non-billable releases a reservation.
- **Fail closed before the provider call.** If the reservation cannot be made or confirmed
  because the ledger database is unreachable (or the commit outcome is ambiguous), the gateway
  answers 503 and does not call the provider. This is tested for a database that is **down**,
  not one that is stalled. It is a different situation **after** the provider has executed:
  the gateway does not turn a real provider outcome into an error. If the settlement cannot be
  confirmed, it reports the provider's outcome with `cost.state` `unconfirmed`, keeps the
  reservation or the settlement that the ledger holds, and never calls the provider again.
- **Original-period settlement.** A reservation settles into the budget period it was made in
  (`test_every_transition_uses_the_stored_period_across_a_month_boundary`,
  `tests/integration/test_ledger_service.py`).
- **Restricted database roles**, as listed under [Architecture](#architecture).
- **Logging.** Prompt text, response text, API keys, the idempotency key and request bodies are
  not written to logs, and tests check log output for them. Redaction works by exact field
  name, so new code that logs sensitive text under a new field name would not be redacted by
  the mechanism; that is a convention, not enforced.
- **Bounded database waits.** Every connection of the gateway's runtime pool (first, additional
  and replacement ones) starts with two PostgreSQL settings, set as connection startup options:

  | Environment variable | Default | Allowed |
  | --- | --- | --- |
  | `LLMGW_DB_LOCK_TIMEOUT_MS` | 2000 | whole milliseconds, 100 to 60000 |
  | `LLMGW_DB_STATEMENT_TIMEOUT_MS` | 10000 | whole milliseconds, 200 to 120000 |

  The statement timeout must be greater than the lock timeout; zero, signs, decimals, units and
  anything out of range stop the gateway at start-up with a message that does not echo the
  value. `lock_timeout` limits **one wait for one lock**; `statement_timeout` limits **one
  statement**, lock waits included. A timeout aborts only that statement and its transaction,
  which the pool rolls back before reusing the connection. In the ledger this means, with no
  change to the existing handling:
  - a timeout on a reserve statement **before `COMMIT` is sent** is a controlled error: the
    transaction is rolled back, nothing is written, no provider is called, and the API answers
    503 `ledger_unavailable`;
  - an error **while `COMMIT` is being processed** is not assumed to have failed: the existing
    conservative ambiguous-commit handling applies (503 `ledger_unavailable`, no provider call,
    but a `reserved` row may exist in the database, see `docs/api/v1.md`);
  - a settle that times out is retried and read back exactly as before. What the API reports
    (`unconfirmed`) is not the same thing as what the database holds: the row may still be
    `reserved` or may already have been settled by an attempt whose confirmation was lost.

  Any other `options` already in the database URL are kept, and these two are appended after
  them. PostgreSQL applies repeated `-c` settings in order, so the later one wins: a test
  against a real PostgreSQL connection uses a URL asking for `lock_timeout=0`,
  `statement_timeout=0` and `work_mem=8MB`, and the server reports the gateway's values with
  `work_mem` still 8MB. Option construction is also unit-tested. Migrations
  are a separate connection with their own 5 s lock timeout, and no database role was changed.
  Tests that need longer waits (the budget stress test holds a lock on purpose) set larger
  values explicitly; the timeouts themselves are tested with short values against real
  PostgreSQL.
- **Container (configuration).** The image runs as a non-root user (uid 10001). In Compose, the gateway and
  migration services drop all Linux capabilities, set `no-new-privileges` and use a read-only
  root file system. The gateway and PostgreSQL ports are published on `127.0.0.1` only.
- **Default-deny Docker build context.** `.dockerignore` is an allowlist, and
  `scripts/dev-env.sh` refuses to create `.env` unless it matches the approved rules exactly
  (checked by its own tests). Paths outside the allowlist stay out of the build context, and
  files named like `.env*`, `*.pem` or `*.key` are excluded even inside allowed directories. See
  the build-context limitation below for what the allowlist does not catch.

## Known limitations

These are known and not yet fixed, unless stated otherwise.

**Availability and resource use**
- **Database waits are bounded per wait, not per request.** Every runtime connection has a
  lock and a statement timeout (see [Bounded database waits](#security-and-financial-correctness)),
  so a reservation blocked behind a held tenant budget lock ends as 503 `ledger_unavailable`
  after the lock timeout, with no provider call, instead of having no configured bound. (A
  blocked settlement is a different case: it is retried and may end `unconfirmed`, below.)
  What this does **not** give you:
  - *No request deadline.* A request runs several statements, may wait up to
    `LLMGW_DB_POOL_TIMEOUT_SECONDS` for a pooled connection (more than once when it settles),
    and settlement makes up to three attempts plus read-backs. The timeouts do not cover a
    network stall between the gateway and PostgreSQL.
  - *Settlement can stay unconfirmed.* The provider has already been called when settlement
    starts. If the lock is held through all three settle attempts, the API reports
    `cost.state = "unconfirmed"` and the row stays `reserved` (counted, never refunded). Same-key
    retries then answer 409 `request_in_progress`. There is no automated recovery tool in R1.
    Longer timeouts would make this rarer but cannot rule it out. A settlement interrupted by
    shutdown is not evidence that it did not commit.
  - *No tenant isolation of availability.* See the next entry.
  - *Pooler compatibility is unverified.* The timeouts are sent as connection startup options;
    whether a given external connection pooler accepts them has not been tested.
- **One tenant can delay others.** Requests waiting on one tenant's budget lock each hold a
  pooled connection, so a tenant with many concurrent requests can use up the pool. Found by
  analysis; not measured.
- **No rate limiting.** `requests_per_minute` is validated but not enforced. Every well-formed
  but wrong API key costs one database lookup and one Argon2 verification (limited per process
  by a semaphore). Replay storms on one tenant are serialised on its budget lock and have not
  been measured.
- **OpenAPI is unauthenticated.** `/docs`, `/redoc` and `/openapi.json` use FastAPI defaults
  and need no key, as do `/healthz` and `/readyz`. The local stack publishes the gateway on
  `127.0.0.1` only, and the gateway is meant to run privately.
- **The Docker image defines no `HEALTHCHECK`.** The Compose service defines its own health
  check against `/healthz`, and the application serves `/healthz` and `/readyz`. The image run
  on its own binds `127.0.0.1` unless `LLMGW_HOST` is set.

**Ledger and operations**
- **Over-bound provider usage.** Exact budget enforcement holds when usage stays within the
  reservation bound, as it always does with the mock. If a provider ever reported more usage
  than reserved, the result is not trusted and recorded as unknown, and the tenant can exceed
  its budget by an amount nobody has quantified.
- **The token bound is a mock rule.** The reservation assumes at most one input token per UTF-8
  byte. That holds for the mock provider. It is not evidence of a safe bound for a real
  tokenizer, and must be revisited before any real provider is added.
- **Reservations left in `reserved` have no supported recovery.** After an ambiguous
  reservation commit, the gateway cannot tell whether the reservation was stored (the provider
  was not called). After an unconfirmed settlement, the ledger holds either the original
  reservation or the completed settlement, and the gateway could not confirm which. A
  reservation that remains `reserved` stays counted against the tenant's budget, and a retry
  with the same idempotency key then answers 409 `request_in_progress`. R1 provides no
  supported administrative recovery mechanism; any manual intervention would need a separately
  reviewed procedure that preserves the ledger invariants. Nothing is refunded automatically.
- **No key revocation tool and no key expiry in R1.** Authentication rejects a key whose
  `revoked_at` is set (tested), but setting `revoked_at` is a manual database step with the
  migration role, not a supported or reviewed procedure.
- **A mid-month budget change** makes that tenant's requests fail with 503
  `budget_config_mismatch` for the rest of the month. This is by design: budgets change at
  period boundaries.
- Behaviour on a real client disconnect is not tested. The same-key retry after a 500 on
  `/v1/generate` follows from the design and has no HTTP test.
- The payload hash is an unkeyed SHA-256, accepted only because R1 data is synthetic.

**Providers**
- Only the mock provider exists. There is a provider interface, but adding a provider also
  needs a registry entry in `main.py`, an allowed value in the configuration code and an entry
  in `config/models.yaml`. Provider portability has not been tested, and a real provider's
  behaviour, costs and error classification have not been exercised.
- No cloud deployment exists.

**Build and CI**
- **Build-context allowlist.** `.dockerignore` allows only a fixed set of paths, but files
  inside the allowed directories (`src/`, `migrations/`, `config/`) enter the build context
  unless an explicit exclusion matches them (`__pycache__`, `*.pyc`, `*.egg-info`, `.env*`,
  `*.pem`, `*.key`). Any other file placed there, whatever its name, is included, and
  `migrations/` and `config/` are copied whole into the image.
- **Branch protection is configured.** Since 2026-11-30, `main` requires pull requests and passing `static`, `test` and `image-scan` checks, including for administrators. See [`docs/ci.md`](docs/ci.md#branch-protection).
- The JUnit gate's minimum test count is a hand-maintained number (see above). The image scan
  depends on a live vulnerability database and on Debian's security repository at build time.
  The Dockerfile no longer pins a BuildKit frontend, so the frontend version depends on the
  builder that runs the build, and the build is not fully reproducible. Dependency pins in
  `constraints.txt` have no hashes, and the Node.js version used for the syntax check in CI is
  not pinned.

## Documentation

- [`docs/integration.md`](docs/integration.md): how an application integrates (credentials,
  requests, idempotency, budgets, errors, retry rules, logging).
- [`docs/api/v1.md`](docs/api/v1.md): the HTTP API reference.
- [`docs/adr/`](docs/adr/): architecture decision records.
- [`docs/ci.md`](docs/ci.md): the CI workflow, image scanning and branch protection.
- Example consumers:
  [`examples/product-description/`](examples/product-description/README.md) and
  [`examples/document-summary/`](examples/document-summary/README.md).
- [`SECURITY.md`](SECURITY.md): supported versions and how to report a vulnerability.
- [`LICENSE`](LICENSE): MIT.
