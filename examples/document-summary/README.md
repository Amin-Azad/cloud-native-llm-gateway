# Example consumer: document summary (Node.js)

Summarises a short text file by calling `llm-gateway` over HTTP. It uses only the public API
(`POST /v1/generate`, `GET /v1/usage`), shares no code with the gateway, and needs no npm
packages: one file using Node's built-in `fetch`. Written in a second language to show the
gateway is not tied to Python. Tested with Node 24; it needs a Node version with global
`fetch`, `AbortSignal.timeout` and top-level `await` (18+ in principle, only 24 was run).

> **Mock mode.** The local gateway uses a deterministic mock provider. Its "summary" is a
> string of pseudo-words such as `tok1a2b3c4d …`, not real text. The point of this example is
> the integration: credentials, idempotency, budgets and error handling. Nothing here has been
> run against a real model provider.

| | |
| --- | --- |
| Tenant | `demo-docs` ($0.50 per UTC month, `mock-small` only, input up to 8000 UTF-8 bytes, output cap 200) |
| Application | `document-summary-example` |
| Model used | `mock-small` (the only model this tenant may use; `LLMGW_MODEL=mock-large` gives a 403) |

The default `max_output_tokens` is 256, but this tenant's cap is 200, so the gateway uses 200
(shown as `max_output_tokens=200` on stderr). The idempotency identity still uses the requested
value, 256.

## Setup

1. Start the local stack (see [Run locally](../../README.md#run-locally)): the gateway answers on
   `http://127.0.0.1:18080` in the default local setup. If yours differs, set `LLMGW_BASE_URL`.
2. Create an API key **in your own terminal**. It is printed once and the gateway stores only a
   hash:

   ```
   python -m llm_gateway.admin create-key --app-id document-summary-example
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
node examples/document-summary/summarise.mjs                  # the bundled sample.txt
node examples/document-summary/summarise.mjs notes.txt        # a UTF-8 text file
node examples/document-summary/summarise.mjs --usage         # this tenant's budget usage
```

The summary goes to **stdout**. Everything else (Idempotency-Key, request id, cost state,
warnings, errors) goes to **stderr**.

| Variable | Meaning | Default |
| --- | --- | --- |
| `LLMGW_API_KEY` | Required. Never printed. Must look like `lgw_<16>_<43>` | none |
| `LLMGW_BASE_URL` | Gateway base URL. `http://` only for localhost / loopback, otherwise `https://`. No credentials, query or fragment in it | `http://127.0.0.1:18080` |
| `LLMGW_MODEL` | Model alias | `mock-small` |
| `LLMGW_MAX_OUTPUT_TOKENS` | Optional. Without it the gateway default (256) applies | unset |
| `LLMGW_IDEMPOTENCY_KEY` | Reuse a key to retry. 1-128 printable ASCII characters, no spaces | a new random UUID per run |
| `LLMGW_TIMEOUT_SECONDS` | Total time limit for one request (`AbortSignal.timeout`) | 120 |

A missing or badly formed key stops the program with exit code 2 and a short message; the key
itself is never printed. Redirects are never followed (so the key cannot be forwarded), TLS
certificates are verified (the program refuses to run if `NODE_TLS_REJECT_UNAUTHORIZED=0`), and
the program never retries by itself. A 200 answer is checked for structure and consistency
(types, a known `cost.state`, amounts that are exact integers no larger than 2^53-1); anything
else exits 21 instead of being trusted or rounded. Error messages are one short line each; this
README has the details.

`LLMGW_MAX_OUTPUT_TOKENS=0` is accepted by the client's own check (any integer is passed on) and
is rejected by the gateway with 422, which is how to see exit 16.

More guarantees, and their limits:
- **Strict 200 handling.** Every documented field must be present; `null` is accepted only where
  `docs/api/v1.md` allows it, and an absent field is malformed (exit 21, no traceback). A replay
  must have `output` and `usage` null and `cost.state` `settled`. A fresh success must have a
  string `output` (an empty string is valid provider output) and `usage`.
- **Safe integers, qualified.** `JSON.parse` turns every number into a double and may already
  have rounded a large one, so the original digits are unknown. The client therefore accepts
  only integers up to 2^53-1 and rejects larger numbers (they cannot be trusted), floats,
  strings and booleans. It cannot tell `66.0` from `66`; both are read as 66, which is exact.
- **Proxies.** Node's `fetch` ignores `HTTP_PROXY` and friends unless `NODE_USE_ENV_PROXY=1` (or
  `--use-env-proxy`) is set. The client refuses to run in that mode (exit 2), because a proxy
  would receive the Authorization header. There is no proxy support.
- **Input file bound.** At most 1 MiB + 1 byte of the file is ever read, so a huge or endless
  file (`/dev/zero`) cannot exhaust memory.
- **Your own key is redacted** (`[REDACTED]`) if the server echoes it, or its secret part, in the
  output or in a field the client prints. This is best effort for the literal text, not a data
  loss prevention tool: a server that encodes or splits the key is not detected. Control
  characters from the server are also replaced by `?`.

## Exit codes

The same table as the Python example.

| Code | Meaning | Retry? |
| --- | --- | --- |
| 0 | Success. Output on stdout (stderr warns if `cost.state` is `unconfirmed`) | no |
| 2 | Local problem: missing/invalid key, bad URL or setting, unreadable or empty file | fix first |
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
the connection dies. To retry: `LLMGW_IDEMPOTENCY_KEY=<that key> node …summarise.mjs <same file>`.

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

```
node examples/document-summary/summarise.mjs --usage
```

It shows `tenant_id: demo-docs`, the period, the limit ($0.50 = 500000 micro-USD) and the spend.
The totals are **cumulative** for the tenant's current UTC month: they include every earlier
request in that period, so compare the values before and after one run, not absolute numbers.
Run it before and after a summary, and also run the Python example (`examples/product-description/`,
tenant `demo-retail`, its own key): each tenant's numbers move only for its own requests. Always
clear a key you no longer need:

```
unset LLMGW_API_KEY
```

## Expected output

Recorded from one real run of this client against the mock gateway in `docker compose` (Node
24, 2026-11-28, tenant `demo-docs`, bundled `sample.txt`), starting from a database with no
earlier spend for that tenant in the period. These are the verified results and exit codes, not a
verbatim terminal transcript (the raw output was not kept).

What to expect in your own run: the result of one request is deterministic for identical input,
model and configuration (`sample.txt` with `mock-small` settles at 103 micro-USD). The tenant
totals shown by `--usage` are cumulative for the current UTC month, so they match the figures
below only on a database with no earlier spend for this tenant in the period. Do not reset the
database to make them match: that deletes the ledger and every stored API key.

| Step | Exit | Result |
| --- | --- | --- |
| `--usage` before (fresh database only) | 0 | no budget period yet: `budget_limit_micro_usd` and `available_micro_usd` are `null`, nothing spent (the period row is created by the first reservation) |
| Summary of `sample.txt` | 0 | budget becomes 500000 after the first reservation; `max_output_tokens=200` (tenant cap, not the default 256); 130 input and 25 output tokens; estimated 559, **settled 103** micro-USD, `cost.state` settled, pricing version `mock-2026-11` |
| Same Idempotency-Key again | 23 | replay: no output, no new charge |
| Same key, different file | 13 | `idempotency_key_reused` |
| `LLMGW_MODEL=mock-large` | 12 | `model_not_allowed` |
| `LLMGW_MAX_OUTPUT_TOKENS=0` | 16 | `validation_error` |
| File over 8000 bytes | 15 | `input_too_large` |
| Well-formed but unknown key | 10 | `unauthenticated` |
| `--usage` after (fresh database only) | 0 | settled 103, one settled request, available 499897; unchanged by the replay and every rejection |
| Revoked key | 10 | `unauthenticated` (HTTP 401) |

The cost follows the integer rule `ceil(tokens x price per 1k / 1000)` per component with the
`mock-small` prices (500 input, 1500 output micro-USD per 1k tokens): 65 + 38 = 103. The
database row (state, cap, tokens, settled amount) matched what the client printed. The
`demo-retail` tenant's periods, requests and credentials were identical before and after.

Not run (cannot be produced by the unchanged local stack): 502 and 504 need the gateway started
with `LLMGW_MOCK_BEHAVIOR=fail` or `unknown`, which `compose.yaml` does not pass through; 402,
503 and the 409 `request_in_progress` need an exhausted budget, a database outage or a stale
reservation. Their handling was exercised only against a throwaway local stub server with canned
responses (not part of this repository), never against the gateway.
