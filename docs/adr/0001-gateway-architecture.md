# ADR 0001: Gateway architecture

- Status: Accepted
- Date: 2026-11-26
- Release: 1

## Context
Applications need to call LLMs without each one managing provider credentials, model choice
and spend. `llm-gateway` is a standalone HTTP service that sits in front of model providers:
it identifies the calling application, applies that tenant's rules and budget, calls the
provider, and records exact spend. It must serve any HTTP client, run locally with no cloud
credentials (mock provider), and contain no business logic of any one consumer.

## Decision
A single async Python service (FastAPI, psycopg 3 async pool, PostgreSQL 17) with five layers
and one orchestration step. The ledger and provider layers are independent: neither imports
the other. Only the request orchestration (`generate.py`) uses both:

| Layer | Responsibility | Knows nothing about |
| --- | --- | --- |
| API (`api/`) | Versioned routes under `/v1`, request/response schemas, error mapping, OpenAPI | SQL, provider SDKs |
| Auth (`auth.py`) | API key → application → tenant | Models, budgets |
| Tenant config (`config.py`) | Load and validate `config/tenants/*.yaml` and `config/models.yaml` at startup; read-only afterwards | HTTP, database |
| Ledger (`ledger/`) | Budget reservation, settlement, idempotency (ADR 0002) | Prompt text, provider SDKs |
| Providers (`providers/`) | One interface; mock adapter in R1, Azure OpenAI in R2 | Tenants, budgets, HTTP clients of the gateway |
| Orchestration (`generate.py`) | Runs the reserve → call → settle flow for one request | SQL details, provider SDKs |

Request flow for `POST /v1/generate`, run by the orchestration: authenticate → resolve tenant → check model allowlist
and input size → estimate maximum cost → reserve in the ledger (short transaction, committed)
→ call the provider with no transaction open → settle in a new transaction → respond.

**Credential → tenant mapping.** Each application listed in a tenant file gets one or more
API keys from an admin CLI. A key has the form `lgw_<key_id>_<secret>`. The secret is 32
random bytes, shown once and stored only as an Argon2id hash. The `api_keys` row stores
`key_id`, `app_id`, `tenant_id`, the hash, and created/revoked timestamps. On each request the
gateway looks up the row by `key_id` and verifies the hash. Argon2 is CPU-bound, so verification
runs in worker threads behind a semaphore (bounded concurrency, per process, default 2, setting `LLMGW_AUTH_CONCURRENCY`; see ADR 0003) and never
blocks the event loop; a burst of requests queues instead of saturating the CPU. The gateway then checks that the
config still places `app_id` under the same `tenant_id`. Config validation rejects an
`app_id` that appears in two tenants, so a key resolves to exactly one tenant. If an
application is moved to another tenant in config, its old keys stop working instead of
silently changing tenant. Requests never carry a tenant id. Request schemas forbid unknown
fields, so a client-sent `tenant_id` is rejected with 422 instead of being ignored silently.

**Provider interface.**

```python
class Provider(Protocol):
    async def generate(self, request: ProviderRequest) -> ProviderResult: ...
```

`ProviderRequest` holds the provider model name, input text, `max_output_tokens` and a
timeout. `ProviderResult` holds an `outcome`, the text, and the input/output token counts. The
adapter classifies the outcome itself, because only it knows when a failure happened:
- `success`: text and real token usage.
- `failed`: the adapter can show the provider did not bill, e.g. the connection was refused
  before any request was sent, or the provider documents that specific error as
  non-billable. An HTTP 4xx status alone is not proof.
- `unknown`: anything ambiguous (timeout, connection reset after sending, 5xx after the
  request was accepted).
When in doubt, an adapter must return `unknown`, never `failed`. The gateway enforces this
at its boundary: a `failed` result releases the reservation only if its `reason` is in the
closed list `NON_BILLABLE_REASONS` (`providers/base.py`, today only the mock's `mock_failed`).
A `failed` with any other reason, none, or a value outside the closed set is treated as
`unknown` with reason `adapter_invalid_result`, logged as `provider_result_invalid` with the
field name `reason` and never its value, and keeps its reservation. A future adapter must
establish, for each specific error, that the provider does not bill it before adding that
reason to the list; a reason existing in the closed set is not enough. The mock adapter is
deterministic: output and token counts are derived from the input, and success / failed /
timeout / unknown are selected by a gateway setting or by a test fixture. The mock adapter
never reads the prompt to choose a behaviour. Adding a provider means adding one adapter, one
entry in the provider registry (`main.py`), an allowed `provider:` value in `config.py` (today
only `mock`) and that value in `models.yaml`. The intent is that the HTTP API and the ledger
interface stay stable when a provider is added. That is a design goal, not a tested property:
only the mock adapter exists in R1, so provider portability has not been tested, and a real
provider may still need ledger changes (for example to its estimate and its billing rules, see
ADR 0002).

**Implementation notes (R1).** `ProviderResult` also carries an optional `reason`: a fixed
short code (`timeout`, `mock_unknown`, ...) used only in logs, never provider text. The
orchestrator does not trust adapters to behave: an adapter that raises an `Exception`, hangs
past its timeout plus a short grace period, or returns an invalid result is recorded as
`unknown`, never `failed`, because the call may have been sent and billed. Only `Exception`
is caught: `asyncio.CancelledError` (client disconnect, shutdown) propagates and is never
turned into a response. The provider is called at most once per request.

*Adapter contract.* An adapter is fully async: it makes no blocking calls, because a blocking
call stalls the event loop and nothing can cut it off. It must not suppress
`asyncio.CancelledError`. It must set its own client timeout below
`provider_timeout_seconds`. The orchestrator's `wait_for` (timeout plus a short grace period)
is a backstop, not a hard deadline: an adapter that blocks the loop or swallows cancellation
defeats it, and the orchestrator cannot detect that, so the timeout is then not guaranteed.

*Result validation.* The orchestrator validates the whole `ProviderResult` before it uses or
logs any field. It must be a `ProviderResult` with an `Outcome` member, and a `success` must
carry a `str` text and `input_tokens` and `output_tokens` that are `int` (not `bool`) and
`>= 0`. A malformed result becomes `unknown` with reason `adapter_invalid_result`, logged
as `provider_result_invalid` with fixed field names and never values. It is never `failed`
(the call may have been billed) and never a success with missing usage. A `reason` outside
the closed set in `providers/base.py` is logged as `unrecognized`.

*Over-bound usage.* A well-formed `success` whose `output_tokens` exceed `max_output_tokens`,
or whose `input_tokens` exceed the UTF-8 byte length of the input (the R1/mock bound; R2
revisits it per provider), is not trusted: it becomes `unknown` with reason
`adapter_invalid_result`. No output is returned, it is never `failed`, and the provider is
not retried. Each breach is logged as `provider_usage_over_cap` or `provider_usage_over_bound`
(counts only) as diagnostic evidence. A result exactly at a bound stays `succeeded`. How to
account for the cost of over-bound usage, and how to reconcile it, is not decided here: it
is designed with the ledger, and a retained reservation does not necessarily cover such a
charge.

*Registry.* The registry `provider: value -> adapter` is built in `main.py`, and the service
refuses to start if a model names a provider with no adapter.

**No business-specific logic.** The core knows only tenants, applications, models, budgets
and requests. A consumer's domain (products, documents) lives only in its own code and prompt
text, which the gateway passes through without inspecting or logging. Example consumers live
in `examples/` and use only the public API.

## Alternatives considered
| Option | Why not |
| --- | --- |
| LiteLLM proxy with its budget feature | Solves the problem off the shelf, but the point here is owning and proving the reservation/settlement correctness under concurrency |
| Azure API Management in front of Azure OpenAI | Cloud-only, no local mock mode, a cost line of its own, and token-based limits rather than an exact spend ledger |
| Tenant id sent by the client, key only proves "some valid app" | Lets any valid key spend another tenant's budget |
| SHA-256 for API key hashes (fine for high-entropy keys) | Argon2id is the conservative choice. Its latency is not measured yet; if measurements show a problem, a verified-key cache is the first option to consider |
| Sync framework (Flask/Django) | Provider calls take seconds; async keeps many in-flight calls cheap without one thread per request |

## Consequences
- Good: tenant isolation is enforced at one point (auth) and cannot be bypassed by request
  content. Providers are swappable, and mock mode needs no credentials.
- Good: the layering keeps the ledger testable on its own against real PostgreSQL.
- Bad / trade-off: config is read only at startup, so changing a tenant needs a restart
  (acceptable for R1). Argon2 adds CPU cost and latency per request; concurrency is
  bounded, the cost is not yet measured.
- Follow-up work: Azure OpenAI adapter (R2). Optional verified-key cache and rate limiting
  go to the backlog.

## How this is tested
- Auth: missing, malformed, unknown, revoked and wrong-secret keys → 401. A body containing
  `tenant_id` → 422. A key whose app was moved to another tenant → 401.
- Authorization: a disallowed model → 403, and the provider spy shows zero calls.
- Config: duplicate `app_id`, unknown model alias, bad budget string → the service refuses to
  start.
- Providers: each mock behaviour is mapped to the correct ledger outcome (details in ADR 0002).
