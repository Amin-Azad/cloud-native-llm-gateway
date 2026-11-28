"""Idempotency helpers (ADR 0002): the Idempotency-Key header and the payload hash.

No I/O and no gateway imports. The payload hash is the identity of a request: SHA-256 of a
canonical JSON of the validated `model`, `input` and `max_output_tokens` AS REQUESTED, with the
API default (256) applied. Values derived from configuration (the effective cap, prices) are
not part of it, so a config change does not change a request's identity. The content itself is
never stored, only this hash. Plain SHA-256 is acceptable for R1's synthetic-only data; review
a keyed HMAC before accepting sensitive data (ADR 0002).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence

# Printable ASCII without spaces, 1-128 characters (docs/api/v1.md). Mirrors the database CHECK.
_KEY = re.compile(r"[!-~]{1,128}", re.ASCII)


class InvalidIdempotencyKey(Exception):
    """The header is unusable. Carries no value: it must never be echoed or logged."""


def parse_idempotency_key(values: Sequence[str]) -> str | None:
    """None if the header is absent. Raises InvalidIdempotencyKey if it is present more than
    once, empty, longer than 128 characters or contains anything but printable ASCII."""
    if not values:
        return None
    if len(values) > 1 or _KEY.fullmatch(values[0]) is None:
        raise InvalidIdempotencyKey
    return values[0]


def canonical_payload(model: str, input_text: str, max_output_tokens: int) -> bytes:
    return json.dumps(
        {"model": model, "input": input_text, "max_output_tokens": max_output_tokens},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def payload_hash(model: str, input_text: str, max_output_tokens: int) -> str:
    """64 lowercase hex characters."""
    return hashlib.sha256(canonical_payload(model, input_text, max_output_tokens)).hexdigest()
