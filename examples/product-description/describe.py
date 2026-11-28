#!/usr/bin/env python3
"""Example consumer: turn a short product spec into a product description.

Uses ONLY the public HTTP API of llm-gateway (POST /v1/generate, GET /v1/usage). Standard
library only, no dependencies. Settings come from environment variables; the API key is never
written to a file, printed or logged. See README.md for setup, exit codes and retry rules.

What this client does on purpose:
  * sends one Idempotency-Key per run and prints it to stderr BEFORE sending;
  * never retries by itself (a retry is a decision for the caller, see README.md);
  * never follows redirects, so the credential cannot be forwarded anywhere else;
  * refuses plain http:// except for loopback addresses; TLS certificates stay verified;
  * never prints the key, the Authorization header, raw exception messages or raw response
    bodies. Text that came from the server is printed only after control characters are removed.
"""

from __future__ import annotations

import argparse
import errno
import http.client
import ipaddress
import json
import math
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid

# --- exit codes (same table in examples/document-summary) ---------------------------------
OK = 0
USAGE = 2  # local problem: missing/invalid key, bad URL or setting, unreadable input
UNAUTHENTICATED = 10  # 401
BUDGET_EXCEEDED = 11  # 402
MODEL_NOT_ALLOWED = 12  # 403
KEY_REUSED = 13  # 409 idempotency_key_reused
IN_PROGRESS = 14  # 409 request_in_progress
TOO_LARGE = 15  # 413
INVALID = 16  # 422
PROVIDER_ERROR = 17  # 502
UNAVAILABLE = 18  # 503 (ledger_unavailable or budget_config_mismatch)
OUTCOME_UNKNOWN = 19  # 504
INTERNAL = 20  # 500
NO_RESPONSE = 21  # network error, client timeout, oversized or malformed response
UNEXPECTED = 22  # any other status, including a refused redirect
REPLAYED = 23  # 200 replay: success, but the output is not stored and is not returned

DEFAULT_BASE_URL = "http://127.0.0.1:18080"
DEFAULT_MODEL = "mock-small"
DEFAULT_TIMEOUT_SECONDS = 120.0
MAX_RESPONSE_BYTES = 1 << 20
MAX_SPEC_BYTES = 1 << 20
MAX_SAFE_INT = 2**53 - 1  # amounts above this are not exact in every JSON client

KEY_RE = re.compile(r"lgw_[a-z2-7]{16}_[A-Za-z0-9_-]{43}")
IDEMPOTENCY_KEY_RE = re.compile(r"[!-~]{1,128}")  # printable ASCII, no spaces (v1.md)
MODEL_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
COST_STATES = ("settled", "released", "unknown", "reserved", "unconfirmed")

SAMPLE_SPEC = (
    "Name: TrailLite 30 backpack\n"
    "Capacity: 30 litres\n"
    "Weight: 780 g\n"
    "Material: recycled ripstop nylon, water-resistant coating\n"
    "Features: padded laptop sleeve, two side bottle pockets, rain cover included\n"
    "Audience: commuters and weekend hikers\n"
)
PROMPT_PREFIX = "Write a short, friendly product description for this product spec:\n\n"

# (status, error.code or None for "any code") -> (exit code, one line). Each line ends "see README".
ERRORS: dict[tuple[int, str | None], tuple[int, str]] = {
    (401, None): (UNAUTHENTICATED, "401 unauthenticated: key missing, wrong or revoked"),
    (402, None): (BUDGET_EXCEEDED, "402 budget_exceeded: nothing was sent to the provider"),
    (403, None): (MODEL_NOT_ALLOWED, "403 model_not_allowed for this tenant"),
    (409, "idempotency_key_reused"): (KEY_REUSED, "409 idempotency_key_reused: key belongs to another request"),
    (409, "request_in_progress"): (IN_PROGRESS, "409 request_in_progress: original not finished"),
    (413, None): (TOO_LARGE, "413 input_too_large"),
    (422, None): (INVALID, "422 validation_error"),
    (500, None): (INTERNAL, "500 internal_error"),
    (502, None): (PROVIDER_ERROR, "502 provider_error: provider failed, not billed"),
    (503, "ledger_unavailable"): (UNAVAILABLE, "503 ledger_unavailable: provider not called"),
    (503, "budget_config_mismatch"): (UNAVAILABLE, "503 budget_config_mismatch: operator problem, stop"),
    (504, None): (OUTCOME_UNKNOWN, "504 outcome_unknown: the call may have been billed"),
}


class Stop(Exception):
    """Carries an exit code and a short message that is safe to print."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# --- settings ---------------------------------------------------------------------------
def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_base_url(raw: str) -> str:
    """Return a normalised base URL, or raise Stop. The raw value is never echoed: a URL can
    carry credentials."""
    problem = "LLMGW_BASE_URL is not acceptable"
    if not raw or any(ord(c) < 33 or ord(c) > 126 for c in raw):
        raise Stop(USAGE, f"{problem} (empty, or contains spaces or non-ASCII characters).")
    try:
        parts = urllib.parse.urlsplit(raw)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError on a bad port
    except ValueError:
        raise Stop(USAGE, f"{problem} (not a valid URL).") from None
    if parts.scheme not in ("http", "https") or not host:
        raise Stop(USAGE, f"{problem} (use http:// or https:// with a host name).")
    if "@" in parts.netloc or parts.username or parts.password:
        raise Stop(USAGE, f"{problem} (credentials in the URL are not allowed).")
    if "?" in raw or "#" in raw:
        raise Stop(USAGE, f"{problem} (no query string or fragment allowed).")
    if parts.scheme == "http" and not _is_loopback(host):
        raise Stop(USAGE, f"{problem} (plain http:// is allowed only for localhost or a "
                          "loopback address; use https:// elsewhere).")
    return raw.rstrip("/")


class Config:
    def __init__(self) -> None:
        env = os.environ
        self.base_url = validate_base_url(env.get("LLMGW_BASE_URL", DEFAULT_BASE_URL))
        key = env.get("LLMGW_API_KEY", "")
        if not key:
            raise Stop(USAGE, "LLMGW_API_KEY is not set. Create a key as described in README.md, "
                              "then: read -rs LLMGW_API_KEY && export LLMGW_API_KEY")
        if not KEY_RE.fullmatch(key):
            raise Stop(USAGE, "LLMGW_API_KEY is not in the expected format "
                              "(lgw_<16 characters>_<43 characters>).")
        self._api_key = key
        _SECRETS[:] = [key, key[21:]]  # key[21:] is the 43-character secret part
        self.model = env.get("LLMGW_MODEL", DEFAULT_MODEL)
        if not MODEL_RE.fullmatch(self.model):
            raise Stop(USAGE, "LLMGW_MODEL is not a valid model alias.")
        raw_tokens = env.get("LLMGW_MAX_OUTPUT_TOKENS")
        self.max_output_tokens: int | None = None
        if raw_tokens is not None:
            # Any integer is passed on: the gateway decides (1-32768; 0 gives 422).
            if not re.fullmatch(r"-?[0-9]{1,9}", raw_tokens):
                raise Stop(USAGE, "LLMGW_MAX_OUTPUT_TOKENS must be an integer.")
            self.max_output_tokens = int(raw_tokens)
        raw_timeout = env.get("LLMGW_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS))
        try:
            self.timeout = float(raw_timeout)
        except ValueError:
            raise Stop(USAGE, "LLMGW_TIMEOUT_SECONDS must be a number.") from None
        if not math.isfinite(self.timeout) or not 0 < self.timeout <= 600:
            raise Stop(USAGE, "LLMGW_TIMEOUT_SECONDS must be between 0 and 600.")
        self.idempotency_key = env.get("LLMGW_IDEMPOTENCY_KEY") or str(uuid.uuid4())
        if not IDEMPOTENCY_KEY_RE.fullmatch(self.idempotency_key):
            raise Stop(USAGE, "LLMGW_IDEMPOTENCY_KEY must be 1-128 printable ASCII characters "
                              "without spaces.")

    def auth_header(self) -> str:
        return f"Bearer {self._api_key}"


# --- HTTP -------------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is never followed, so the Authorization header cannot leave."""

    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003, ANN201
        return None


# Certificate and host name verification stay at the library default (enabled). Proxy settings
# from the environment (HTTP_PROXY etc.) are NOT used: a proxy would receive the Authorization
# header, whatever the loopback check said about the gateway URL.
_OPENER = urllib.request.build_opener(_NoRedirect(), urllib.request.ProxyHandler({}))


def _read_limited(resp) -> bytes | None:  # noqa: ANN001
    data = resp.read(MAX_RESPONSE_BYTES + 1)
    return None if len(data) > MAX_RESPONSE_BYTES else data


def _network_detail(exc: BaseException) -> str:
    inner = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    code = errno.errorcode.get(inner.errno, "") if isinstance(inner, OSError) and inner.errno else ""
    return f"{type(inner).__name__} {code}".strip()


def send(request: urllib.request.Request, timeout: float) -> tuple[int, bytes | None]:
    """One request, no retry. Returns (status, body or None if oversized/unreadable)."""
    try:
        with _OPENER.open(request, timeout=timeout) as resp:
            return resp.status, _read_limited(resp)
    except urllib.error.HTTPError as err:  # every non-2xx status, including a refused 3xx
        try:
            return err.code, _read_limited(err)
        except (OSError, http.client.HTTPException):
            return err.code, None
        finally:
            err.close()
    except (OSError, http.client.HTTPException) as exc:  # refused, reset, timeout, TLS ...
        raise Stop(NO_RESPONSE, f"no usable response ({_network_detail(exc)}); see README for "
                   "when a retry with the SAME Idempotency-Key is safe.") from None


def parse_object(raw: bytes | None) -> dict | None:
    if raw is None:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
        return None
    return value if isinstance(value, dict) else None


# --- reading the answer -----------------------------------------------------------------
_SECRETS: list[str] = []  # this client's own key and its secret part, set by Config


def clean(text: str, limit: int | None = None) -> str:
    """Server text is shown only after (1) this client's own key, if the server echoed it, is
    replaced by [REDACTED] (best effort: the literal key and its secret part, not a DLP), and
    (2) control and format characters, which could drive a terminal, are shown as ?."""
    for secret in _SECRETS:
        text = text.replace(secret, "[REDACTED]")
    text = "".join(
        "?" if unicodedata.category(c) in ("Cc", "Cf") and c not in "\n\t" else c for c in text
    )
    return text if limit is None else text[:limit]


def is_amount(value: object, *, nullable: bool = False, negative: bool = False) -> bool:
    """A JSON integer that is exact in every client. Floats, strings, booleans and values above
    2**53-1 are rejected, never rounded."""
    if value is None:
        return nullable
    return type(value) is int and abs(value) <= MAX_SAFE_INT and (negative or value >= 0)


def _gateway_error(body: dict | None, code: str, outcome: str, states: tuple[str, ...]) -> bool:
    """True only for the gateway's own error body: the error code, the outcome, a request id and
    a cost.state that all agree."""
    err = body.get("error") if body else None
    cost = body.get("cost") if body else None
    rid = body.get("request_id") if body else None
    return (
        isinstance(err, dict) and err.get("code") == code
        and body.get("outcome") == outcome
        and isinstance(rid, str) and 0 < len(rid) <= 64
        and isinstance(cost, dict) and cost.get("state") in states
    )


def explain_error(status: int, body: dict | None) -> tuple[int, str]:
    err = body.get("error") if body else None
    code = err.get("code") if isinstance(err, dict) else None
    code = code if isinstance(code, str) else None
    # 502 and 504 are claims about billing, so they need the gateway's own error code AND the
    # matching ledger fields. A bare 502/504 (a proxy, a load balancer) is ambiguous: the call
    # may have been made and billed, and only the same Idempotency-Key is safe to retry.
    if status == 502 and _gateway_error(body, "provider_error", "failed", ("released",)):
        return PROVIDER_ERROR, f"{ERRORS[(502, None)][1]} (see README)"
    if status == 504 and _gateway_error(body, "outcome_unknown", "unknown", ("unknown", "unconfirmed")):
        return OUTCOME_UNKNOWN, f"{ERRORS[(504, None)][1]} (see README)"
    if status in (502, 504):
        return NO_RESPONSE, (f"{status} without the gateway's confirming ledger fields: outcome "
                             "ambiguous, it may have been billed. Retry with the SAME key only "
                             "(see README)")
    entry = ERRORS.get((status, code)) or ERRORS.get((status, None))
    if entry:
        return entry[0], f"{entry[1]} (see README)"
    if status in (409, 503):
        return NO_RESPONSE, f"{status} without a recognised error.code (see README)"
    if 300 <= status < 400:
        return UNEXPECTED, f"redirect {status} refused; the key was not forwarded (see README)"
    return UNEXPECTED, f"unexpected HTTP status {status} (see README)"


def _stop_for_status(status: int, raw: bytes | None) -> Stop:
    code, message = explain_error(status, parse_object(raw))
    return Stop(code, message)


def _malformed() -> Stop:
    return Stop(NO_RESPONSE, "200 response with an unexpected structure; not trusted (see README)")


def _cost_ok(cost: object) -> bool:
    """All four fields are present (an absent field is not a null). cost.state is known and the
    estimate is an amount; unconfirmed has null settled/uncertain amounts, every other state has
    both."""
    keys = ("state", "estimated_micro_usd", "settled_micro_usd", "uncertain_micro_usd")
    if not isinstance(cost, dict) or not all(k in cost for k in keys) or cost["state"] not in COST_STATES:
        return False
    unconfirmed = cost["state"] == "unconfirmed"
    return is_amount(cost.get("estimated_micro_usd")) and all(
        is_amount(cost.get(k), nullable=unconfirmed) and (cost.get(k) is None) == unconfirmed
        for k in ("settled_micro_usd", "uncertain_micro_usd")
    )


# --- the two operations -----------------------------------------------------------------
def _read_spec(path: str | None) -> str:
    if path is None:
        return SAMPLE_SPEC
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_SPEC_BYTES + 1)
    except OSError as exc:
        raise Stop(USAGE, f"cannot read the spec ({type(exc).__name__}).") from None
    if len(data) > MAX_SPEC_BYTES:
        raise Stop(USAGE, "the spec file is larger than 1 MiB.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Stop(USAGE, "the spec is not valid UTF-8.") from None
    if not text.strip():
        raise Stop(USAGE, "the spec is empty.")
    return text


def run_generate(cfg: Config, spec_path: str | None) -> int:
    spec = _read_spec(spec_path)
    payload: dict[str, object] = {"model": cfg.model, "input": PROMPT_PREFIX + spec}
    if cfg.max_output_tokens is not None:
        payload["max_output_tokens"] = cfg.max_output_tokens
    request = urllib.request.Request(
        cfg.base_url + "/v1/generate",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": cfg.auth_header(),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Idempotency-Key": cfg.idempotency_key,
        },
    )
    # Printed BEFORE sending, so it is known even if the connection dies. It is operational
    # metadata, not a secret, but do not collect it in production logs without a reason.
    print(f"Idempotency-Key: {cfg.idempotency_key}", file=sys.stderr)
    status, raw = send(request, cfg.timeout)
    if status != 200:
        raise _stop_for_status(status, raw)
    return _show_generate(parse_object(raw))


def _show_generate(body: dict | None) -> int:
    if body is None:
        raise _malformed()
    required = ("request_id", "outcome", "output", "max_output_tokens", "usage", "cost", "replayed")
    if not all(k in body for k in required):  # an absent field is not the same as null
        raise _malformed()
    rid, cost, output, usage = body["request_id"], body["cost"], body["output"], body["usage"]
    if not (
        isinstance(rid, str) and 0 < len(rid) <= 64
        and body["outcome"] == "succeeded"
        and type(body["replayed"]) is bool
        and _cost_ok(cost)
        and is_amount(body["max_output_tokens"])
        and (usage is None or (isinstance(usage, dict) and is_amount(usage.get("input_tokens"))
                               and is_amount(usage.get("output_tokens"))))
    ):
        raise _malformed()
    state = cost["state"]
    if body["replayed"]:
        # A 200 replay is a settled request: output and usage are null (v1.md).
        if output is not None or usage is not None or state != "settled":
            raise _malformed()
        print(f"Replay of an earlier request (request_id={clean(rid)}, cost.state={state}): "
              "the gateway stores no output, so there is none to show. Nothing new was charged.",
              file=sys.stderr)
        return REPLAYED
    # A fresh success carries a string output (an empty string is valid provider output) and usage.
    if not (isinstance(output, str) and usage is not None and state in ("settled", "unconfirmed")):
        raise _malformed()
    if state == "unconfirmed":
        print("warning: the provider answered but the final ledger write is unconfirmed; the "
              "output is valid. Check --usage later; do not repeat the request.", file=sys.stderr)
    print(clean(output))
    parts = [f"request_id={clean(rid)}", f"cost.state={state}",
             f"max_output_tokens={body['max_output_tokens']}"]
    if usage:
        parts += [f"input_tokens={usage['input_tokens']}", f"output_tokens={usage['output_tokens']}"]
    if cost["settled_micro_usd"] is not None:
        parts.append(f"settled_micro_usd={cost['settled_micro_usd']}")
    print(", ".join(parts), file=sys.stderr)
    return OK


def run_usage(cfg: Config) -> int:
    request = urllib.request.Request(
        cfg.base_url + "/v1/usage",
        method="GET",
        headers={"Authorization": cfg.auth_header(), "Accept": "application/json"},
    )
    status, raw = send(request, cfg.timeout)
    if status != 200:
        raise _stop_for_status(status, raw)
    body = parse_object(raw)
    counts = body.get("requests") if body else None
    states = ("reserved", "settled", "released", "unknown")
    keys = ("tenant_id", "period", "budget_limit_micro_usd", "reserved_micro_usd",
            "settled_micro_usd", "uncertain_micro_usd", "available_micro_usd", "requests")
    if not (
        body and all(k in body for k in keys)  # nullable fields must be present, as null
        and isinstance(body.get("tenant_id"), str) and isinstance(body.get("period"), str)
        and is_amount(body.get("budget_limit_micro_usd"), nullable=True)
        and all(is_amount(body.get(n)) for n in
                ("reserved_micro_usd", "settled_micro_usd", "uncertain_micro_usd"))
        and is_amount(body.get("available_micro_usd"), nullable=True, negative=True)
        and isinstance(counts, dict) and all(is_amount(counts.get(s)) for s in states)
    ):
        raise _malformed()
    print(f"tenant_id: {clean(body['tenant_id'], 64)}")
    print(f"period: {clean(body['period'], 16)}")
    for name in ("budget_limit_micro_usd", "reserved_micro_usd", "settled_micro_usd",
                 "uncertain_micro_usd", "available_micro_usd"):
        print(f"{name}: {'null' if body.get(name) is None else body[name]}")
    print("requests: " + ", ".join(f"{s}={counts[s]}" for s in states))
    return OK


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Turn a short product spec into a description via llm-gateway.",
        epilog="Settings come from LLMGW_* environment variables; see README.md.",
    )
    parser.add_argument("spec", nargs="?", help="UTF-8 spec file (default: a built-in sample)")
    parser.add_argument("--usage", action="store_true",
                        help="show this tenant's budget usage (GET /v1/usage) and exit")
    args = parser.parse_args(argv)
    try:
        cfg = Config()
        return run_usage(cfg) if args.usage else run_generate(cfg, args.spec)
    except Stop as stop:
        print(f"error: {stop.message}", file=sys.stderr)
        return stop.code
    except Exception as exc:  # noqa: BLE001 - a bug must not print a traceback (it could hold data)
        print(f"error: unexpected failure ({type(exc).__name__}).", file=sys.stderr)
        return UNEXPECTED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
