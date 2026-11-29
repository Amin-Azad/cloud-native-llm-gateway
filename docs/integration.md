# Integrating an application with llm-gateway

This guide is for the developer of an application that calls `llm-gateway` over HTTP. It
explains how to get a credential, how to call `POST /v1/generate`, how idempotency keys and
budgets work, how to handle every error, and what the gateway does and does not log.

It follows the API reference (`docs/api/v1.md`) and the ADRs (0001 architecture, 0002 spend
ledger, 0003 API key authentication). If this guide and `docs/api/v1.md` ever disagree, the API
reference wins; please report the difference.

**Status of what is described.** The gateway is release R1: it runs locally with a **mock**
provider only. No real model provider has been called, and nothing here has been tested against
one. Costs in the local setup are fake prices chosen for testing. Two small example
applications use only the public API: `examples/product-description/` (Python) and
`examples/document-summary/` (Node.js). Both were run once against the local mock gateway in
Docker Compose (2026-11-28): success, replay, a reused key with a different payload, a
disallowed model, an invalid token limit, oversized input, an invalid credential, and (Node
only) a revoked credential all returned the documented status and the exact integer cost, and
each tenant's ledger moved only for its own requests. The 502, 504, 402, 503 and 409
`request_in_progress` paths were **not** exercised against the real gateway; the clients' handling
of them was checked only against a local stub with canned responses.

## 1. What the gateway does for you

For each call it:
1. identifies your application from its API key and derives the **tenant** from it;
2. checks that the tenant may use the requested model and that the input is not too large;
3. checks the tenant has budget left and **reserves** the worst-case cost;
4. calls the model provider once;
5. records the exact cost ("settles") and answers.

It does **not**: retry a provider call, rate-limit requests (the `requests_per_minute` tenant
setting is reserved and not enforced, so there is no 429), cache answers, stream, or store the
prompt or the answer. Your application owns any retry decisions (section 7).

## 2. Getting a credential

- A **tenant** (your team or customer) owns one or more **applications**. Each application has
  its own API key. An operator adds your application to the tenant's config file under
  `config/tenants/` (the gateway reads config at startup, so a restart is needed) and creates
  the key:

      python -m llm_gateway.admin create-key --app-id <app_id>

- The key is printed **once**. The gateway stores only an Argon2id hash and cannot show it
  again. There is no key-recovery; create a new one if it is lost.
- Key format: `lgw_<key_id>_<secret>`: `lgw_`, 16 characters `a-z` / `2-7`, `_`, 43 characters
  `A-Z a-z 0-9 _ -`. Anything else is a malformed key and gets a 401.
- Send it as `Authorization: Bearer <key>`. The word `Bearer` is case-sensitive in v1.
- Keep it in a secret store or an environment variable. Never commit it, put it in a URL, or
  log it. Do not type it on a command line, where it lands in shell history and the process
  list; read it with `read -rs` or from your secret store.
- **The tenant comes only from the key.** Never send a tenant id: a `tenant_id` field in the
  body is an unknown field and is rejected with 422.
- Every credential problem (missing, malformed, unknown, wrong secret, revoked, or an
  application that was moved to another tenant) gives the same 401 with no detail. A key whose
  application moved tenants stops working instead of silently changing tenant.
- Authentication rejects a key whose `revoked_at` is set (tested). R1 has **no revocation tool
  or workflow and no key expiry**: setting `revoked_at` is a manual database step with the
  migration role, not a supported or reviewed procedure.
- Clients: never follow redirects with the credential attached, use `https://` for anything
  that is not on loopback, and keep certificate verification on. The local stack serves plain
  HTTP on `127.0.0.1` only; TLS termination is the deployment's job and has not been tested here.

## 3. Calling `POST /v1/generate`

Headers: `Authorization` (required), `Content-Type: application/json` (required),
`Idempotency-Key` (optional but recommended, section 4).

```json
{ "model": "mock-small", "input": "Summarise: ...", "max_output_tokens": 200 }
```

| Field | Rules |
| --- | --- |
| `model` | Required. An alias from the tenant's allowlist. An unknown model and a model the tenant may not use both give 403 |
| `input` | Required, non-empty. Limited to the tenant's `max_input_bytes` **UTF-8 bytes** (not characters), else 413. A body far larger than that is refused with 413 while it is being read |
| `max_output_tokens` | Optional integer 1-32768, **default 256**. `null` is a 422 |

Unknown fields are rejected (422). Ignore unknown fields in responses.

**The effective cap.** The provider is called with `min(requested, tenant limit, model limit)`,
and the reservation is priced with it. The response field `max_output_tokens` is this effective
cap. Example: tenant `demo-docs` has a limit of 200, so a request without `max_output_tokens`
(default 256) runs with 200. A cap below 256 is valid configuration. The default 256 is fixed
for all of v1, because it is part of a request's identity (section 4).

### Response (200)

```json
{
  "request_id": "6f1c…",
  "model": "mock-small",
  "outcome": "succeeded",
  "output": "…",
  "max_output_tokens": 200,
  "usage": { "input_tokens": 12, "output_tokens": 40 },
  "cost": {
    "state": "settled",
    "estimated_micro_usd": 312,
    "settled_micro_usd": 66,
    "uncertain_micro_usd": 0,
    "pricing_version": "mock-2026-11",
    "budget_period": "2026-11"
  },
  "replayed": false,
  "created_at": "2026-11-26T10:15:00Z"
}
```

- `outcome`: `succeeded`, `failed`, `unknown`, or `in_progress` (only on a replay of a request
  that has not finished). `output` is `null` unless this response carries a fresh `succeeded`
  result, and **always `null` on a replay**.
- `usage` is `null` when the provider reported none.
- Money is an integer in **micro-USD** (1 USD = 1,000,000). Never use floats for it.
- `cost.state`:

| `cost.state` | Meaning |
| --- | --- |
| `settled` | Real cost recorded (`settled_micro_usd` set, `uncertain_micro_usd` 0) |
| `released` | The provider did not bill; nothing charged |
| `unknown` | Outcome ambiguous; the amount stays charged as `uncertain_micro_usd`. No output |
| `reserved` | Replay of a request still in flight, or one whose worker stopped. Estimate held |
| `unconfirmed` | The gateway could not confirm its final ledger write. `settled_micro_usd` and `uncertain_micro_usd` are `null` |

`unconfirmed` exists only in the API and is never stored: the ledger always keeps either the
reservation or the settlement, so spend is never lost. **If the provider succeeded but
settlement is unconfirmed, you still get 200 with the output.** Use it, do not repeat the
request, and check the state later with the same `Idempotency-Key` or `GET /v1/usage`.

## 4. Idempotency keys

`Idempotency-Key` makes a retry safe. Rules:
- 1-128 printable ASCII characters, **no spaces**. An empty, too long, non-ASCII or repeated
  header gives 422 (with the usual fixed message; the value is never echoed or logged).
- Keys are scoped to the **tenant**, not the application: all applications of one tenant share
  one namespace, so use unique keys (a UUID per operation). Different tenants never collide.
- A request's identity is the SHA-256 of its validated `model`, `input` and `max_output_tokens`
  (default 256 filled in). The gateway stores that hash, not the content.

| You send | You get |
| --- | --- |
| New key | A normal request |
| Same key, same request | The original record with `replayed: true` and `output: null`. No provider call, nothing new charged. Status mirrors the original: 200, 502, 504, or 409 `request_in_progress`. Works in any later month |
| Same key, different request | 409 `idempotency_key_reused`, in every state of the original, with no ledger fields |
| Same key while the original is still running | 409 `request_in_progress` at once (does not wait for the provider) |

**A replay never returns the output**, because the gateway does not store it. If you lost the
answer to a request that succeeded, the same key cannot get it back; a new key is a new billed
call.

**Same-key protection requires** the same tenant, an identical validated payload, and a valid
key. Without a key there is **no duplicate protection**: a retry is a new, separately billed
request.

### Why the provider is called at most once per key

The guarantee is "at most one gateway-initiated provider call per tenant and key". It is not
exactly-once execution: an `unknown` call may or may not have run at the provider. It comes
from four things working together:
1. a database unique constraint on `(tenant_id, idempotency_key)`;
2. the reservation row is inserted with `ON CONFLICT DO NOTHING` in the **same transaction** as
   the budget check, so two concurrent duplicates cannot both reserve (the second waits for the
   first's short reserve transaction, then sees the conflict);
3. the provider is called only **after the reservation commit is confirmed**; if the commit is
   ambiguous the gateway answers 503 and does not call the provider;
4. the orchestration calls the provider exactly once, never retries it, and settlement retries
   re-read the row and never repeat the call.

Two gateway processes with concurrent duplicates are tested on a real PostgreSQL (one provider
call). A retry after an **ambiguous** outcome can still be the *first* provider call, if the
original request never got as far as calling the provider.

**Check order.** Security and validation checks always run first and are never skipped for a
key: authentication (401), content type and the `Idempotency-Key` header (422), body size cap
(413), body validation (422), model allowlist (403), input byte limit (413). Only then is the
key looked up. This order is the specified behaviour. Tests pin individual steps (the 401
before header validation and before the allowlist; the allowlist before the key lookup; the
body cap and the byte limit before any reservation), but no test checks the whole sequence, so
for example the order of the content-type check and the header check is specified, not
verified. After that, **an existing key is answered before any budget, pricing or config
rejection**: a retry of an accepted request gets its replay or 409 even if the budget is now
used up or the original ran in an earlier month. Consequence: if the tenant's allowlist or
input limit changed after a request ran and was billed, a retry with the same key can get 403
or 413 even though the original was billed. A request rejected before any reservation (401,
402, 403, 413, 422) stores nothing, so its key can be used again.

## 5. Budgets

- Each tenant has a monthly budget in the tenant config. A **period** is a UTC calendar month
  (`YYYY-MM`), taken from the database clock.
- Before calling the provider the gateway reserves the **worst-case** cost: the input's UTF-8
  byte length as input tokens plus the effective output cap, at the model's prices. If that does
  not fit in what is left, the call is refused with **402** and the provider is not called. So a
  tenant close to its limit is refused earlier than its real spend would justify.
- After the call, the real cost replaces the reservation. A reservation always settles into the
  period where it was made, even across a month boundary.
- A budget change in the config **takes effect in the next period**. The limit is stored with
  each period; a gateway whose configured limit differs from the stored one answers **503
  `budget_config_mismatch`** and records nothing. Do not edit budgets mid-month.
- 402 can also mean the period holds spend the gateway could not quantify (see limitations);
  an operator must reconcile it.
- `GET /v1/usage[?period=YYYY-MM]` returns the **calling tenant's** numbers (the tenant is
  taken from the key): `budget_limit_micro_usd`, `reserved_micro_usd`, `settled_micro_usd`,
  `uncertain_micro_usd`, `available_micro_usd` and request counts per state. Keep the four
  amounts apart: *reserved* is an estimate for requests in flight, *settled* is real cost,
  *uncertain* is spend whose outcome is unknown and is **never refunded automatically**. A bad
  `period` gives 422. `budget_limit_micro_usd` and `available_micro_usd` are `null` when the
  period has no record yet.
- Not separately tested: that a changed budget in the config actually applies from the next
  period. Tests cover the refusal (503 `budget_config_mismatch`, stored limit untouched), and
  the next-period behaviour follows from the limit being stored per period (ADR 0002).

## 6. Errors

Every error has `{"error": {"code": "...", "message": "..."}}`. Branch on `error.code`; for an
unknown code, fall back to the HTTP status. If the request reached the ledger (502, 504, 409
`request_in_progress`, replays) the body also carries the generate fields (`request_id`,
`outcome`, `cost`, ...). Do not show or log the raw body of an error response; read the code.

| HTTP | `error.code` | Provider called | Meaning and action |
| --- | --- | --- | --- |
| 401 | `unauthenticated` | No | Missing or bad key. Fix the credential |
| 402 | `budget_exceeded` | No | Estimate does not fit, or unquantified spend in the period. Wait for the next period or send a smaller request |
| 403 | `model_not_allowed` | No | Unknown or not allowed model |
| 409 | `idempotency_key_reused` | No | Same key, different request. Use a new key |
| 409 | `request_in_progress` | No (this time) | Original not finished |
| 413 | `input_too_large` | No | Input over `max_input_bytes`, or a body over the size cap |
| 422 | `validation_error` | No | Bad body, bad header, unknown field. Fixed message; nothing is echoed |
| 500 | `internal_error` | Not guaranteed | Unexpected gateway error |
| 502 | `provider_error` | Yes, once | Provider failed and did not bill: `cost.state` `released`, `outcome` `failed`. Only this combination is a billing statement (see below) |
| 503 | `ledger_unavailable` | No | Ledger unreachable, or its reservation commit not confirmed |
| 503 | `budget_config_mismatch` | No | Gateway processes disagree on the tenant's budget |
| 504 | `outcome_unknown` | Yes, once | Provider timed out or the result is ambiguous; `outcome` `unknown`, `cost.state` `unknown` (or `unconfirmed`). May have been billed |

If the gateway cannot read its key store, you get 503 `ledger_unavailable`, not 401.

**Do not trust a bare 502 or 504.** A reverse proxy, load balancer or network device can return
those statuses too, with a plain-text or HTML body. Treat a 502 as "the provider failed and was
not billed" only when the body is the gateway's own: `error.code` `provider_error`, `outcome`
`failed`, `cost.state` `released`, and a `request_id`. Treat a 504 as the gateway's recorded
unknown outcome only when `error.code` is `outcome_unknown` with `outcome` `unknown` and a
`request_id`. Anything else (a bare status, a 502 with `cost.state` `unconfirmed`, mismatching
fields) is **ambiguous**: the request may have reached the gateway and the provider and been
billed. Retry only with the same `Idempotency-Key`, a bounded number of times, and never with a
new key. The example clients exit 21 for this case. How a real proxy behaves is not tested here;
the stub checks only cover canned responses.

## 7. Retry rules

The gateway never retries a provider call for you. Do not add blind automatic retries. Decide
per error:

| Situation | Rule |
| --- | --- |
| Network error, client timeout | Retry with the **same** key, a bounded number of times. Safe: it can never cause a second provider call. If the original never reached the provider, this is the first call |
| 503 `ledger_unavailable` | Bounded **same-key** retry with pauses. The reservation may or may not have been recorded; if it was left behind, the retry gets 409 `request_in_progress` |
| 503 `budget_config_mismatch` | **Stop** and contact the operator. Retrying will not help |
| 500 | Bounded same-key retry (see the note below) |
| 409 `request_in_progress` | Same key, a few tries with pauses, then **stop** and contact the operator: a stuck reservation answers 409 until an operator resolves it. The gateway does not send a `Retry-After` header (none is set in the code; no test asserts its absence) |
| 502 confirmed by the gateway (code, outcome and ledger fields as above) | A same-key retry is safe but pointless: it replays the stored 502. A **new** key after a confirmed non-billable 502 is a **new operation**, not an idempotent retry; it is allowed because nothing was charged |
| 504 confirmed by the gateway | A same-key retry is safe but pointless: it replays the stored outcome. A new key **may be a second billed call**; do not do it without checking the provider's records |
| 502 or 504 **not** confirmed (bare status, proxy page, mismatching or missing ledger fields) | **Ambiguous.** Same key only, bounded. Never a new key: the call may already have been billed |
| 200 with `replayed: true` | Success already happened; there is no output to return. Do not repeat with a new key unless you accept paying again |
| 200 with `cost.state` `unconfirmed` | Success. Use the output. Do not repeat |
| 401, 402, 403, 409 `idempotency_key_reused`, 413, 422 | **Never retry unchanged.** Change the credential, model, input or key, or wait for the next period |

Use pauses with backoff for the retried cases, and set the client timeout above the gateway's
provider timeout (an operator setting, default 30 seconds, at most 300).

**Note on 500.** A 500 can come from any unexpected failure. Because of the mechanisms in
section 4, a same-key retry cannot cause a second provider call, so it is safe to retry. No
automated test forces an unexpected 500 after a reservation on `/v1/generate` and then retries;
the existing 500 tests cover the generic crash response and its logging. Treat "same-key retry
after a 500 is safe" as following from the design, not as a tested HTTP path.

## 8. What the gateway does and does not log

Only what the existing tests cover is claimed here.

- **Not logged** (tests check the log output): the API key, its secret part, the stored hash
  and the `Authorization` header value, for successful, failed (401, revoked, corrupt-hash)
  and provider-error (502, 504) requests; the prompt text; the output text; the
  `Idempotency-Key` value and the payload hash, across new, replayed, reused, in-progress and
  invalid-header requests; request bodies; and values or field names from a rejected request
  (422 answers are a fixed message that echoes nothing).
- **Logged:** one line per request with the HTTP method (only a standard verb, else `OTHER`),
  the **route template** such as `/v1/generate` (never the raw path), the status and the
  duration; diagnostic events with fixed field names; and, for failures, the **exception type
  only** (no message, no traceback). The uvicorn access log is switched off.
- **Stored in the database** (ADR 0002): your tenant, application and key id; the model alias;
  prices and `pricing_version`; token counts; the input's **byte length**; cost amounts and
  state; timestamps; the idempotency key and an unkeyed SHA-256 of the request. There are
  **no prompt or response columns**. Because the hash is unkeyed, someone with database read
  access could confirm a guess of a prompt; this is accepted in R1 only because the data is
  synthetic, and a keyed hash must be reviewed before any sensitive data.
- **Not covered:** logs of anything in front of the gateway (a reverse proxy or load
  balancer), your own client's logs, and the provider's own logging in a future real
  deployment. Keep prompts and keys out of those too.

## 9. Known limitations

- **No duplicate protection without an `Idempotency-Key`.** A retry is a new, billed request.
- **A stuck `reserved` row answers 409 `request_in_progress`** for its key until an operator
  resolves it (after an ambiguous reservation commit or an unconfirmed settlement). There is no
  admin tool for this yet.
- **Same-key retries after config changes:** if the tenant's allowlist or input limit changed
  after a request ran and was billed, a retry with the same key can get 403 or 413.
- **Applications of one tenant share one key namespace.** Use unique keys.
- **No revocation tool or workflow, and no key expiry.** A key with `revoked_at` set is
  rejected, but setting it is a manual database step with the migration role, not a supported
  or reviewed procedure.
- **Over-bound provider usage:** if a provider ever reports more usage than the reservation
  allows, the result is not trusted: the call is recorded `unknown` (504, no output), the larger
  of the estimate and the reported cost is held as uncertain, and a tenant's total can exceed its
  budget by an amount nobody has quantified. Such a tenant may be refused (402) until an operator
  reconciles. This cannot happen with the mock, and was not tested with a real provider.
- **A tenant that stalls can delay others.** Requests waiting on a tenant's budget lock each
  hold a database connection from a pool shared by all tenants. A tenant with many concurrent
  requests, or a stalled lock, can use up the pool and slow other tenants. Found by analysis while stress-testing budgets; no test measures it, and
  it is not fixed in R1.
- **Replays never return the output**, and replay storms on one tenant are serialised on its
  budget lock (not measured).
- **R1 is mock-only.** Real providers add token overhead, so their estimates and reasons for
  "not billed" are decided in R2. The server's own connection limits, slow-client protection and
  TLS belong to the deployment. A real client disconnect during a call is not tested.

## 10. Checklist for your client

- Read the key from the environment or a secret store; never print it.
- Validate the base URL: `https://` unless loopback; no embedded credentials; do not follow
  redirects.
- Send `Idempotency-Key` on every call and keep it until you have a final answer.
- Branch on HTTP status and `error.code`; do not show raw error bodies. Confirm a 502 or 504 with
  the gateway's own fields before acting on it (section 6).
- Check a 200 strictly: required fields present (an absent field is not a null), amounts exact
  integers, a replay with `output` and `usage` null and `cost.state` `settled`. An empty string is
  valid provider `output`. Do not use a JSON parser that rounds large integers silently.
- Do not send the key through an HTTP proxy; do not print server-controlled text without
  removing control characters (and your own key, if you echo server text anywhere).
- Treat 200 with `replayed: true` and with `unconfirmed` as described above.
- Retry only as in section 7, with a bound and pauses.
- Use `GET /v1/usage` to check spend; it is scoped to your tenant by the key.
- Do not put prompts or keys in your own logs.
