"""Exact integer cost arithmetic (ADR 0002). No floats, no Decimal, no I/O.

Rounding rule: every component is rounded UP to a whole micro-USD:
    cost = ceil(tokens * price_per_1k / 1000)   per component, then summed.
The same rule prices the reservation (upper bound) and the settlement (actual usage). It is
monotonic in tokens, so actual usage within the reserved bound can never cost more than the
estimate. Python integers cannot overflow; callers range-check against bigint before any
value is written (`fits_bigint`).
"""

from __future__ import annotations

BIGINT_MAX = 2**63 - 1


def fits_bigint(value: int) -> bool:
    return 0 <= value <= BIGINT_MAX


def component_cost(tokens: int, price_per_1k: int) -> int:
    """ceil(tokens * price_per_1k / 1000) for non-negative integers."""
    if tokens < 0 or price_per_1k < 0:
        raise ValueError("tokens and price must not be negative")
    return -((-tokens * price_per_1k) // 1000)


def cost_micro_usd(
    input_tokens: int, output_tokens: int, input_price_per_1k: int, output_price_per_1k: int
) -> int:
    return component_cost(input_tokens, input_price_per_1k) + component_cost(
        output_tokens, output_price_per_1k
    )


def estimate_micro_usd(
    input_bytes: int, max_output_tokens: int, input_price_per_1k: int, output_price_per_1k: int
) -> int:
    """Upper bound: one input token per UTF-8 byte, and the full output cap."""
    return cost_micro_usd(input_bytes, max_output_tokens, input_price_per_1k, output_price_per_1k)


def reported_cost_or_none(
    input_tokens: int | None,
    output_tokens: int | None,
    input_price_per_1k: int,
    output_price_per_1k: int,
) -> int | None:
    """Cost of provider-reported usage, or None if it cannot be represented in bigint.

    A count that is missing or does not fit bigint is not multiplied at all (an adapter could
    report an absurdly large int), and a cost above bigint is not returned.
    """
    if input_tokens is None or output_tokens is None:
        return None
    if not (fits_bigint(input_tokens) and fits_bigint(output_tokens)):
        return None
    cost = cost_micro_usd(input_tokens, output_tokens, input_price_per_1k, output_price_per_1k)
    return cost if fits_bigint(cost) else None
