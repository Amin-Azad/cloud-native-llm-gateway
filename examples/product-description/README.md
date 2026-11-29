# Example consumer: product description (Python)

Turns a short product spec into a product description by calling `llm-gateway` over HTTP. It
uses only the public API (`POST /v1/generate`, `GET /v1/usage`), shares no code with the
gateway, and needs no dependencies: Python 3 standard library only.

> **Mock mode.** The local gateway uses a deterministic mock provider. Its "description" is a
> string of pseudo-words such as `tok1a2b3c4d …`, not real text. The point of this example is
> the integration: credentials, idempotency, budgets and error handling. Nothing here has been
> run against a real model provider.

| | |
| --- | --- |
| Tenant | `demo-retail` ($5.00 per UTC month, `mock-small` and `mock-large`, input up to 4000 UTF-8 bytes, output cap 300) |
| Application | `product-description-example` |
| Model used | `mock-small` (change with `LLMGW_MODEL`) |

## Setup

1. Start the local stack (see [Run locally](../../README.md#run-locally)): the gateway answers on
   `http://127.0.0.1:18080` in the default local setup. If yours differs, set `LLMGW_BASE_URL`.
2. Create an API key **in your own terminal**. It is printed once and the gateway stores only a
   hash:

   ```
   python -m llm_gateway.admin create-key --app-id product-description-example
   ```

   The command needs `LLMGW_MIGRATION_DATABASE_URL` (the migration-role connection string of the
   local database) in its environment.
3. Put the key in your shell **without writing it into a file or a command line**: run the
   command below, paste the key, press Enter (nothing is echoed).

   ```
   read -rs LLMGW_API_KEY && export LLMGW_API_KEY
   ```

   Then clear the terminal scrollback if the key was shown there. Never put the key in a
   script, a `.env` file, a README or a shell history line.

## Run

```
python3 examples/product-description/describe.py                 # built-in sample spec
python3 examples/product-description/describe.py my-spec.txt     # a spec file (UTF-8)
python3 examples/product-description/describe.py --usage         # this tenant's budget usage
```

The description goes to **stdout**. Everything else (Idempotency-Key, request id, cost state,
warnings, errors) goes to **stderr**.

| Variable | Meaning | Default |
| --- | --- | --- |
| `LLMGW_API_KEY` | Required. Never printed. Must look like `lgw_<16>_<43>` | none |
| `LLMGW_BASE_URL` | Gateway base URL. `http://` only for localhost / loopback, otherwise `https://`. No credentials, query or fragment in it | `http://127.0.0.1:18080` |
| `LLMGW_MODEL` | Model alias | `mock-small` |
| `LLMGW_MAX_OUTPUT_TOKENS` | Optional. Without it the gateway default (256) applies | unset |
| `LLMGW_IDEMPOTENCY_KEY` | Reuse a key to retry. 1-128 printable ASCII characters, no spaces | a new random UUID per run |
| `LLMGW_TIMEOUT_SECONDS` | Socket timeout of each network read (not a total deadline) | 120 |

A missing or badly formed key stops the program with exit code 2 and a short message; the key
itself is never printed. Redirects are never followed (so the key cannot be forwarded), TLS
certificates are verified, and the program never retries by itself. A 200 answer is checked for
structure and consistency (types, a known `cost.state`, amounts that are exact integers no
larger than 2^53-1); anything else exits 21 instead of being trusted or rounded. Error messages
are one short line each; this README has the details.

`LLMGW_MAX_OUTPUT_TOKENS=0` is accepted by the client's own check (any integer is passed on) and
is rejected by the gateway with 422, which is how to see exit 16.

More guarantees, and their limits:
- **Strict 200 handling.** Every documented field must be present; `null` is accepted only where
  `docs/api/v1.md` allows it, and an absent field is malformed (exit 21, no traceback). A replay
  must have `output` and `usage` null and `cost.state` `settled`. A fresh success must have a
  string `output` (an empty string is valid provider output) and `usage`.
- **Proxies.** Proxy variables such as `HTTP_PROXY` are ignored on purpose: a proxy would receive
  the Authorization header. There is no proxy support.
- **Your own key is redacted** (`[REDACTED]`) if the server echoes it, or its secret part, in the
  output or in a field the client prints. This is best effort for the literal text, not a data
  loss prevention tool: a server that encodes or splits the key is not detected. Control
  characters from the server are also replaced by `?`.

## Exit codes

| Code | Meaning | Retry? |
| --- | --- | --- |
| 0 | Success. Output on stdout (stderr warns if `cost.state` is `unconfirmed`) | no |
| 2 | Local problem: missing/invalid key, bad URL or setting, unreadable or empty spec | fix first |
| 10 | 401 `unauthenticated` | never unchanged |
| 11 | 402 `budget_exceeded` | never unchanged |
| 12 | 403 `model_not_allowed` | never unchanged |
| 13 | 409 `idempotency_key_reused` | never unchanged |
| 14 | 409 `request_in_progress` | same key, a few times, then stop |
| 15 | 413 `input_too_large` | never unchanged |
| 16 | 422 `validation_error` | never unchanged |
| 17 | 502 confirmed by the gateway's own fields (`error.code` `provider_error`, `outcome` `failed`, `cost.state` `released`): not billed | same key replays it; a new key is a new operation |
| 18 | 503 `ledger_unavailable` or `budget_config_mismatch` | see below |
| 19 | 504 confirmed by the gateway's own fields (`error.code` `outcome_unknown`, `outcome` `unknown`, `cost.state` `unknown` or `unconfirmed`): may have been billed | same key replays it; see below |
| 20 | 500 `internal_error` | same key, bounded |
| 21 | No usable answer: network error, client timeout, oversized or malformed response, a 409/503 without a recognised `error.code`, or a **502/504 the gateway did not confirm** (for example from a proxy, or a 502 with `cost.state` `unconfirmed`). The outcome is **ambiguous** and the call may have been billed | same key only, bounded; never a new key |
| 22 | Any other status, including a redirect (refused) | no |
| 23 | 200 replay: the earlier request succeeded, but no output is stored or returned | see below |

## When is a retry with the SAME key safe?

The Idempotency-Key is printed to stderr **before** the request is sent, so you have it even if
the connection dies. To retry: `LLMGW_IDEMPOTENCY_KEY=<that key> python3 …describe.py <same spec>`.

Same-key protection holds only if all of these are true: the same tenant (same credential's
tenant), a payload that is identical after validation (same model, same input, same
`max_output_tokens`), and a valid key. It guarantees **at most one provider call per tenant
and key**, not exactly-once execution.

- **Safe and useful** (the same key can never cause a second provider call):
  network error or client timeout (21), 503 `ledger_unavailable` (18), 500 (20), and 409
  `request_in_progress` (14). Make a few tries with pauses, then **stop** and contact the
  operator: a request whose reservation was left behind answers 409 until an operator resolves
  it.
  One caveat for an ambiguous outcome such as a timeout: if the original request never reached
  the gateway's provider call, the retry with the same key is the *first* provider call.
- **A bare 502 or 504 is not a billing statement.** Only a response that carries the gateway's
  own error code *and* matching ledger fields gives exit 17 or 19. Any other 502/504 (a reverse
  proxy or load balancer can produce them) exits 21 as **ambiguous**: the call may have been
  made and billed. Retry only with the same key, a few times; the gateway then replays the
  real outcome, or, if the request never got that far, makes the first provider call.
- **Safe but pointless:** a confirmed 502 (17) or 504 (19). A same-key retry only replays the stored
  outcome; it never calls the provider again.
- **New key:** after a *confirmed non-billable* 502 a new key is fine, but it is a **new
  operation**, not an idempotent retry. After a 504 the first call may have been billed, so a
  new key may be a second billed call. This example does not recommend it.
- **503 `budget_config_mismatch`** (also 18): stop and contact the operator. Retrying will not
  help.
- **Never retry unchanged:** 401, 402, 403, 409 `idempotency_key_reused`, 413, 422.
- **Exit 23 (replay):** you re-sent a key whose original succeeded. The gateway stores no
  output, so you cannot get the text back with that key. If you lost the output, running the
  request again with a **new** key is a new billed call.
- **Without a key there is no protection.** This example always sends one.

The Idempotency-Key is operational metadata, not a secret, which is why it is printed. In a
production application, do not copy keys into logs indiscriminately; log a request id instead.

## Compare two tenants with `--usage`

The gateway tracks every tenant separately. After a run, ask for the usage of this key's tenant:

```
python3 examples/product-description/describe.py --usage
```

It shows `tenant_id: demo-retail`, the period, the limit and the spend. The totals are
**cumulative** for the tenant's current UTC month: they include every earlier request in that
period, so compare the values before and after one run, not absolute numbers. Then do the same
with the other example (`examples/document-summary/`, tenant `demo-docs`, its own key): its
numbers do not move when this example runs, and the reverse. Always clear a key you no longer
need:

```
unset LLMGW_API_KEY
```

## Expected output

Recorded from real runs of this client against the mock gateway in `docker compose`
(2026-11-28, tenant `demo-retail`), starting from a database with no earlier spend for that
tenant in the period. These are verified results, not a verbatim terminal transcript (the raw
output was not kept).

What to expect in your own run: the result of one request is deterministic for identical input,
model and configuration (the built-in spec with `mock-small` settles at 41 micro-USD). The tenant
totals shown by `--usage` are cumulative for the current UTC month, so they match the figures
below only on a database with no earlier spend for this tenant in the period. Do not reset the
database to make them match: that deletes the ledger and every stored API key.

| Step | Result |
| --- | --- |
| Authentication, then a generation with the built-in spec | success; **41 micro-USD settled**, `cost.state` settled |
| Same Idempotency-Key again | replay (exit 23), no new charge |
| Same key, different spec | `idempotency_key_reused` (exit 13) |
| Model the tenant may not use | `model_not_allowed` (exit 12) |
| `LLMGW_MAX_OUTPUT_TOKENS=0` | `validation_error` (exit 16) |
| Oversized input | `input_too_large` (exit 15) |
| Invalid credential | `unauthenticated` (exit 10) |

On that fresh database, afterwards the tenant's ledger showed exactly one settled request, 41 micro-USD settled, zero
reserved and zero uncertain, and it stayed that way while the Node example ran for the other
tenant.

Not run (cannot be produced by the unchanged local stack): 502 and 504 need the gateway started
with `LLMGW_MOCK_BEHAVIOR=fail` or `unknown`, which `compose.yaml` does not pass through; 402,
503 and the 409 `request_in_progress` need an exhausted budget, a database outage or a stale
reservation. Their handling was exercised only against a throwaway local stub server with canned
responses (not part of this repository), never against the gateway.
