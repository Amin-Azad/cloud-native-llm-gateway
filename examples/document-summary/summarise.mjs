#!/usr/bin/env node
// Example consumer: summarise a short text file.
//
// Uses ONLY the public HTTP API of llm-gateway (POST /v1/generate, GET /v1/usage). No npm
// packages: Node's built-in fetch. Settings come from environment variables; the API key is
// never written to a file, printed or logged. See README.md for setup, exit codes and retries.
//
// What this client does on purpose:
//   * sends one Idempotency-Key per run and prints it to stderr BEFORE sending;
//   * never retries by itself (a retry is a decision for the caller, see README.md);
//   * never follows redirects (redirect: "manual"), so the credential cannot be forwarded;
//   * refuses plain http:// except for loopback addresses; TLS verification stays on;
//   * never prints the key, the Authorization header, raw exception messages or raw response
//     bodies. Text that came from the server is printed only after control characters are removed.

import { randomUUID } from "node:crypto";
import { closeSync, openSync, readSync } from "node:fs";
import { isIP } from "node:net";
import { constants } from "node:os";
import { fileURLToPath } from "node:url";

// --- exit codes (same table in examples/product-description) ---------------------------
const OK = 0;
const USAGE = 2; // local problem: missing/invalid key, bad URL or setting, unreadable input
const UNAUTHENTICATED = 10; // 401
const BUDGET_EXCEEDED = 11; // 402
const MODEL_NOT_ALLOWED = 12; // 403
const KEY_REUSED = 13; // 409 idempotency_key_reused
const IN_PROGRESS = 14; // 409 request_in_progress
const TOO_LARGE = 15; // 413
const INVALID = 16; // 422
const PROVIDER_ERROR = 17; // 502
const UNAVAILABLE = 18; // 503 (ledger_unavailable or budget_config_mismatch)
const OUTCOME_UNKNOWN = 19; // 504
const INTERNAL = 20; // 500
const NO_RESPONSE = 21; // network error, client timeout, oversized or malformed response
const UNEXPECTED = 22; // any other status, including a refused redirect
const REPLAYED = 23; // 200 replay: success, but the output is not stored and not returned

const DEFAULT_BASE_URL = "http://127.0.0.1:18080";
const DEFAULT_MODEL = "mock-small";
const DEFAULT_TIMEOUT_SECONDS = 120;
const MAX_RESPONSE_BYTES = 1 << 20;
const MAX_FILE_BYTES = 1 << 20;

const KEY_RE = /^lgw_[a-z2-7]{16}_[A-Za-z0-9_-]{43}$/;
const IDEMPOTENCY_KEY_RE = /^[!-~]{1,128}$/; // printable ASCII, no spaces (v1.md)
const MODEL_RE = /^[A-Za-z0-9._:-]{1,64}$/;
const COST_STATES = ["settled", "released", "unknown", "reserved", "unconfirmed"];
// Error names that may be printed. Anything else is never shown.
const KNOWN_ERRNO = new Set([...Object.keys(constants.errno), "ENOTFOUND", "EAI_AGAIN"]);

const PROMPT_PREFIX = "Summarise this text in at most three sentences:\n\n";

// "status" or "status/error.code" -> [exit code, one line]. Each line ends "see README".
const ERRORS = {
  401: [UNAUTHENTICATED, "401 unauthenticated: key missing, wrong or revoked"],
  402: [BUDGET_EXCEEDED, "402 budget_exceeded: nothing was sent to the provider"],
  403: [MODEL_NOT_ALLOWED, "403 model_not_allowed for this tenant"],
  "409/idempotency_key_reused": [KEY_REUSED, "409 idempotency_key_reused: key belongs to another request"],
  "409/request_in_progress": [IN_PROGRESS, "409 request_in_progress: original not finished"],
  413: [TOO_LARGE, "413 input_too_large"],
  422: [INVALID, "422 validation_error"],
  500: [INTERNAL, "500 internal_error"],
  502: [PROVIDER_ERROR, "502 provider_error: provider failed, not billed"],
  "503/ledger_unavailable": [UNAVAILABLE, "503 ledger_unavailable: provider not called"],
  "503/budget_config_mismatch": [UNAVAILABLE, "503 budget_config_mismatch: operator problem, stop"],
  504: [OUTCOME_UNKNOWN, "504 outcome_unknown: the call may have been billed"],
};

/** A stop carries an exit code and a short message that is safe to print. */
class Stop extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

const isObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

/** A JSON integer in the safe range. JSON.parse may ALREADY have rounded a larger number, so the
 *  original digits are unknown; such a value is above the safe range and is rejected. Floats,
 *  strings and booleans are rejected too. (66.0 is read as 66: JSON.parse cannot tell them apart.) */
const isAmount = (v, { nullable = false, negative = false } = {}) =>
  v === null ? nullable : Number.isSafeInteger(v) && (negative || v >= 0);

// --- settings -------------------------------------------------------------------------
function isLoopback(hostname) {
  if (hostname === "localhost") return true;
  const host = hostname.replace(/^\[|\]$/g, ""); // URL keeps the brackets of IPv6 literals
  return (isIP(host) === 4 && host.startsWith("127.")) || host === "::1";
}

/** Returns a normalised base URL, or throws Stop. The raw value is never echoed: a URL can
 *  carry credentials. */
function validateBaseUrl(raw) {
  const problem = "LLMGW_BASE_URL is not acceptable";
  if (!raw || /[^\x21-\x7e]/.test(raw)) {
    throw new Stop(USAGE, `${problem} (empty, or contains spaces or non-ASCII characters).`);
  }
  let url;
  try {
    url = new URL(raw);
  } catch {
    throw new Stop(USAGE, `${problem} (not a valid URL).`);
  }
  if ((url.protocol !== "http:" && url.protocol !== "https:") || !url.hostname) {
    throw new Stop(USAGE, `${problem} (use http:// or https:// with a host name).`);
  }
  if (url.username || url.password || url.host.includes("@")) {
    throw new Stop(USAGE, `${problem} (credentials in the URL are not allowed).`);
  }
  if (raw.includes("?") || raw.includes("#")) {
    throw new Stop(USAGE, `${problem} (no query string or fragment allowed).`);
  }
  if (url.protocol === "http:" && !isLoopback(url.hostname)) {
    throw new Stop(
      USAGE,
      `${problem} (plain http:// is allowed only for localhost or a loopback address; use https:// elsewhere).`,
    );
  }
  return raw.replace(/\/+$/, "");
}

function loadConfig(env) {
  if (env.NODE_TLS_REJECT_UNAUTHORIZED === "0") {
    throw new Stop(USAGE, "NODE_TLS_REJECT_UNAUTHORIZED=0 disables certificate checks; refusing to run.");
  }
  // Node 24 can route fetch through HTTP_PROXY/HTTPS_PROXY when asked to (off by default). A proxy
  // would receive the Authorization header, so that opt-in is refused.
  const proxyOptIn = env.NODE_USE_ENV_PROXY ?? "";
  if (
    (proxyOptIn !== "" && proxyOptIn !== "0") ||
    /use-env-proxy/.test(env.NODE_OPTIONS ?? "") ||
    process.execArgv.some((a) => a.includes("use-env-proxy"))
  ) {
    throw new Stop(USAGE, "environment proxy support (NODE_USE_ENV_PROXY / --use-env-proxy) is on; refusing to send the key through a proxy.");
  }
  const baseUrl = validateBaseUrl(env.LLMGW_BASE_URL ?? DEFAULT_BASE_URL);
  const apiKey = env.LLMGW_API_KEY ?? "";
  if (!apiKey) {
    throw new Stop(
      USAGE,
      "LLMGW_API_KEY is not set. Create a key as described in README.md, then: read -rs LLMGW_API_KEY && export LLMGW_API_KEY",
    );
  }
  if (!KEY_RE.test(apiKey)) {
    throw new Stop(USAGE, "LLMGW_API_KEY is not in the expected format (lgw_<16 characters>_<43 characters>).");
  }
  const model = env.LLMGW_MODEL ?? DEFAULT_MODEL;
  if (!MODEL_RE.test(model)) throw new Stop(USAGE, "LLMGW_MODEL is not a valid model alias.");
  let maxOutputTokens;
  if (env.LLMGW_MAX_OUTPUT_TOKENS !== undefined) {
    // Any integer is passed on: the gateway decides (1-32768; 0 gives 422).
    if (!/^-?[0-9]{1,9}$/.test(env.LLMGW_MAX_OUTPUT_TOKENS)) {
      throw new Stop(USAGE, "LLMGW_MAX_OUTPUT_TOKENS must be an integer.");
    }
    maxOutputTokens = Number(env.LLMGW_MAX_OUTPUT_TOKENS);
  }
  const timeoutSeconds = Number(env.LLMGW_TIMEOUT_SECONDS ?? DEFAULT_TIMEOUT_SECONDS);
  if (!Number.isFinite(timeoutSeconds) || timeoutSeconds <= 0 || timeoutSeconds > 600) {
    throw new Stop(USAGE, "LLMGW_TIMEOUT_SECONDS must be a number between 0 and 600.");
  }
  const idempotencyKey = env.LLMGW_IDEMPOTENCY_KEY || randomUUID();
  if (!IDEMPOTENCY_KEY_RE.test(idempotencyKey)) {
    throw new Stop(USAGE, "LLMGW_IDEMPOTENCY_KEY must be 1-128 printable ASCII characters without spaces.");
  }
  SECRETS.push(apiKey, apiKey.slice(21)); // the 43-character secret part
  return { baseUrl, apiKey, model, maxOutputTokens, timeoutSeconds, idempotencyKey };
}

// --- HTTP -----------------------------------------------------------------------------
/** Reads at most MAX_RESPONSE_BYTES; returns null if the body is larger. */
async function readLimited(response) {
  if (!response.body) return Buffer.alloc(0);
  const chunks = [];
  let total = 0;
  for await (const chunk of response.body) {
    total += chunk.length;
    if (total > MAX_RESPONSE_BYTES) {
      await response.body.cancel().catch(() => {});
      return null;
    }
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

/** The error's name and, if the runtime provides one, a recognised errno name (looked for on
 *  the error, its cause and the cause's nested errors). Never a message. */
function networkDetail(err) {
  const nested = Array.isArray(err?.cause?.errors) ? err.cause.errors : [];
  const codes = [err?.code, err?.cause?.code, ...nested.map((e) => e?.code)];
  const code = codes.find((c) => typeof c === "string" && KNOWN_ERRNO.has(c));
  const name = err instanceof Error && /^[A-Za-z]{1,40}$/.test(err.name) ? err.name : "Error";
  return code ? `${name} ${code}` : name;
}

/** One request, no retry. Returns { status, raw } where raw is null if oversized. */
async function send(url, init, timeoutSeconds) {
  try {
    const response = await fetch(url, {
      ...init,
      redirect: "manual", // a 3xx comes back as a plain response; nothing is forwarded
      signal: AbortSignal.timeout(timeoutSeconds * 1000),
    });
    return { status: response.status, raw: await readLimited(response) };
  } catch (err) {
    throw new Stop(
      NO_RESPONSE,
      `no usable response (${networkDetail(err)}); see README for when a retry with the SAME Idempotency-Key is safe.`,
    );
  }
}

function parseObject(raw) {
  if (raw === null) return null;
  try {
    const value = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(raw));
    return isObject(value) ? value : null;
  } catch {
    return null;
  }
}

// --- reading the answer ---------------------------------------------------------------
const SECRETS = []; // this client's own key and its secret part, set by loadConfig

/** Server text is shown only after (1) this client's own key, if the server echoed it, is replaced
 *  by [REDACTED] (best effort: the literal key and its secret part, not a DLP), and (2) control and
 *  format characters, which could drive a terminal, are shown as ?. */
function clean(text, limit = Infinity) {
  for (const secret of SECRETS) text = text.split(secret).join("[REDACTED]");
  return text.replace(/[\p{Cc}\p{Cf}]/gu, (ch) => (ch === "\n" || ch === "\t" ? ch : "?")).slice(0, limit);
}

/** True only for the gateway's own error body: the error code, the outcome, a request id and a
 *  cost.state that all agree. */
function gatewayError(body, code, outcome, states) {
  return (
    isObject(body?.error) &&
    body.error.code === code &&
    body.outcome === outcome &&
    typeof body.request_id === "string" &&
    body.request_id.length > 0 &&
    body.request_id.length <= 64 &&
    isObject(body.cost) &&
    states.includes(body.cost.state)
  );
}

function explainError(status, body) {
  const code = isObject(body?.error) && typeof body.error.code === "string" ? body.error.code : null;
  // 502 and 504 are claims about billing, so they need the gateway's own error code AND the
  // matching ledger fields. A bare 502/504 (a proxy, a load balancer) is ambiguous: the call may
  // have been made and billed, and only the same Idempotency-Key is safe to retry.
  if (status === 502 && gatewayError(body, "provider_error", "failed", ["released"])) {
    return [PROVIDER_ERROR, `${ERRORS[502][1]} (see README)`];
  }
  if (status === 504 && gatewayError(body, "outcome_unknown", "unknown", ["unknown", "unconfirmed"])) {
    return [OUTCOME_UNKNOWN, `${ERRORS[504][1]} (see README)`];
  }
  if (status === 502 || status === 504) {
    return [
      NO_RESPONSE,
      `${status} without the gateway's confirming ledger fields: outcome ambiguous, it may have been billed. Retry with the SAME key only (see README)`,
    ];
  }
  const entry = ERRORS[`${status}/${code}`] ?? ERRORS[status];
  if (entry) return [entry[0], `${entry[1]} (see README)`];
  if (status === 409 || status === 503) return [NO_RESPONSE, `${status} without a recognised error.code (see README)`];
  if (status >= 300 && status < 400) return [UNEXPECTED, `redirect ${status} refused; the key was not forwarded (see README)`];
  return [UNEXPECTED, `unexpected HTTP status ${status} (see README)`];
}

function stopForStatus(status, raw) {
  const [code, message] = explainError(status, parseObject(raw));
  return new Stop(code, message);
}

const malformed = () => new Stop(NO_RESPONSE, "200 response with an unexpected structure; not trusted (see README)");

/** All four fields are present (an absent field is not a null). cost.state is known and the
 *  estimate is an amount; unconfirmed has null settled/uncertain amounts, every other state has
 *  both. */
function costOk(cost) {
  const keys = ["state", "estimated_micro_usd", "settled_micro_usd", "uncertain_micro_usd"];
  if (!isObject(cost) || !keys.every((k) => k in cost) || !COST_STATES.includes(cost.state)) return false;
  const unconfirmed = cost.state === "unconfirmed";
  return (
    isAmount(cost.estimated_micro_usd) &&
    ["settled_micro_usd", "uncertain_micro_usd"].every(
      (k) => isAmount(cost[k], { nullable: unconfirmed }) && (cost[k] === null) === unconfirmed,
    )
  );
}

// --- the two operations ---------------------------------------------------------------
function readInput(path) {
  let data;
  try {
    // At most MAX_FILE_BYTES + 1 bytes are ever read, so a huge file or an endless one such as
    // /dev/zero cannot exhaust memory; the extra byte shows that the file is too large.
    const fd = openSync(path, "r");
    try {
      const buf = Buffer.alloc(MAX_FILE_BYTES + 1);
      let total = 0;
      while (total < buf.length) {
        const n = readSync(fd, buf, total, buf.length - total, null);
        if (n === 0) break;
        total += n;
      }
      data = buf.subarray(0, total);
    } finally {
      closeSync(fd);
    }
  } catch (err) {
    throw new Stop(USAGE, `cannot read the input file (${err instanceof Error ? err.name : "Error"}).`);
  }
  if (data.length > MAX_FILE_BYTES) throw new Stop(USAGE, "the input file is larger than 1 MiB.");
  let text;
  try {
    text = new TextDecoder("utf-8", { fatal: true }).decode(data);
  } catch {
    throw new Stop(USAGE, "the input file is not valid UTF-8.");
  }
  if (!text.trim()) throw new Stop(USAGE, "the input file is empty.");
  return text;
}

async function runGenerate(cfg, path) {
  const text = readInput(path);
  const payload = { model: cfg.model, input: PROMPT_PREFIX + text };
  if (cfg.maxOutputTokens !== undefined) payload.max_output_tokens = cfg.maxOutputTokens;
  // Printed BEFORE sending, so it is known even if the connection dies. It is operational
  // metadata, not a secret, but do not collect it in production logs without a reason.
  console.error(`Idempotency-Key: ${cfg.idempotencyKey}`);
  const { status, raw } = await send(
    `${cfg.baseUrl}/v1/generate`,
    {
      method: "POST",
      headers: {
        Authorization: `Bearer ${cfg.apiKey}`,
        "Content-Type": "application/json",
        Accept: "application/json",
        "Idempotency-Key": cfg.idempotencyKey,
      },
      body: JSON.stringify(payload),
    },
    cfg.timeoutSeconds,
  );
  if (status !== 200) throw stopForStatus(status, raw);
  return showGenerate(parseObject(raw));
}

function showGenerate(body) {
  const required = ["request_id", "outcome", "output", "max_output_tokens", "usage", "cost", "replayed"];
  if (!body || !required.every((k) => k in body)) throw malformed(); // absent is not the same as null
  const { request_id: rid, cost, output, usage, replayed } = body;
  if (
    !(
      typeof rid === "string" &&
      rid.length > 0 &&
      rid.length <= 64 &&
      body.outcome === "succeeded" &&
      typeof replayed === "boolean" &&
      costOk(cost) &&
      isAmount(body.max_output_tokens) &&
      (usage === null || (isObject(usage) && isAmount(usage.input_tokens) && isAmount(usage.output_tokens)))
    )
  ) {
    throw malformed();
  }
  if (replayed) {
    // A 200 replay is a settled request: output and usage are null (v1.md).
    if (output !== null || usage !== null || cost.state !== "settled") throw malformed();
    console.error(
      `Replay of an earlier request (request_id=${clean(rid)}, cost.state=${cost.state}): ` +
        "the gateway stores no output, so there is none to show. Nothing new was charged.",
    );
    return REPLAYED;
  }
  // A fresh success carries a string output (an empty string is valid provider output) and usage.
  if (!(typeof output === "string" && usage !== null && (cost.state === "settled" || cost.state === "unconfirmed"))) {
    throw malformed();
  }
  if (cost.state === "unconfirmed") {
    console.error(
      "warning: the provider answered but the final ledger write is unconfirmed; the output is valid. " +
        "Check --usage later; do not repeat the request.",
    );
  }
  console.log(clean(output));
  const parts = [`request_id=${clean(rid)}`, `cost.state=${cost.state}`, `max_output_tokens=${body.max_output_tokens}`];
  if (usage) parts.push(`input_tokens=${usage.input_tokens}`, `output_tokens=${usage.output_tokens}`);
  if (cost.settled_micro_usd !== null) parts.push(`settled_micro_usd=${cost.settled_micro_usd}`);
  console.error(parts.join(", "));
  return OK;
}

async function runUsage(cfg) {
  const { status, raw } = await send(
    `${cfg.baseUrl}/v1/usage`,
    { method: "GET", headers: { Authorization: `Bearer ${cfg.apiKey}`, Accept: "application/json" } },
    cfg.timeoutSeconds,
  );
  if (status !== 200) throw stopForStatus(status, raw);
  const body = parseObject(raw);
  const states = ["reserved", "settled", "released", "unknown"];
  const counts = body?.requests;
  if (
    !(
      body &&
      typeof body.tenant_id === "string" &&
      typeof body.period === "string" &&
      isAmount(body.budget_limit_micro_usd, { nullable: true }) &&
      ["reserved_micro_usd", "settled_micro_usd", "uncertain_micro_usd"].every((n) => isAmount(body[n])) &&
      isAmount(body.available_micro_usd, { nullable: true, negative: true }) &&
      isObject(counts) &&
      states.every((s) => isAmount(counts[s]))
    )
  ) {
    throw malformed();
  }
  console.log(`tenant_id: ${clean(body.tenant_id, 64)}`);
  console.log(`period: ${clean(body.period, 16)}`);
  for (const n of ["budget_limit_micro_usd", "reserved_micro_usd", "settled_micro_usd", "uncertain_micro_usd", "available_micro_usd"]) {
    console.log(`${n}: ${body[n] ?? "null"}`);
  }
  console.log("requests: " + states.map((s) => `${s}=${counts[s]}`).join(", "));
  return OK;
}

async function main(argv) {
  const args = argv.filter((a) => a !== "--usage");
  const wantUsage = args.length !== argv.length;
  if (args.length > 1 || args.some((a) => a.startsWith("-"))) {
    console.error("error: usage: summarise.mjs [FILE] | summarise.mjs --usage");
    return USAGE;
  }
  try {
    const cfg = loadConfig(process.env);
    if (wantUsage) return await runUsage(cfg);
    const defaultFile = fileURLToPath(new URL("./sample.txt", import.meta.url));
    return await runGenerate(cfg, args[0] ?? defaultFile);
  } catch (err) {
    if (err instanceof Stop) {
      console.error(`error: ${err.message}`);
      return err.code;
    }
    console.error(`error: unexpected failure (${err instanceof Error ? err.name : "Error"}).`);
    return UNEXPECTED;
  }
}

process.exitCode = await main(process.argv.slice(2));
