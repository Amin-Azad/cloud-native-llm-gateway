"""Exact integer cost arithmetic (ADR 0002). No database."""

from __future__ import annotations

import random

import pytest

from llm_gateway.ledger import (
    BIGINT_MAX,
    component_cost,
    cost_micro_usd,
    estimate_micro_usd,
    fits_bigint,
    reported_cost_or_none,
)


@pytest.mark.parametrize(
    ("tokens", "price", "expected"),
    [
        (0, 500, 0),
        (1, 500, 1),  # 0.5 rounds UP to 1
        (2, 500, 1),  # exactly 1
        (3, 500, 2),  # 1.5 -> 2
        (1000, 500, 500),
        (1001, 500, 501),  # 500.5 -> 501
        (1, 1, 1),  # a thousandth of a micro-USD still costs one
        (999, 1, 1),
        (1000, 1, 1),
        (1001, 1, 2),
        (7, 0, 0),  # a free model costs nothing
        (256, 1500, 384),
    ],
)
def test_each_component_rounds_up(tokens, price, expected):
    assert component_cost(tokens, price) == expected


def test_the_total_is_the_sum_of_two_separately_rounded_components():
    # 1 input token at 1 micro/1k and 1 output token at 1 micro/1k: 1 + 1, not ceil(2/1000).
    assert cost_micro_usd(1, 1, 1, 1) == 2
    assert estimate_micro_usd(15, 256, 500, 1500) == 8 + 384 == 392


def test_negative_inputs_are_refused():
    with pytest.raises(ValueError):
        component_cost(-1, 5)
    with pytest.raises(ValueError):
        component_cost(1, -5)


def test_the_arithmetic_is_integer_and_exact_far_beyond_float_precision():
    big = 10**30  # float would lose the low digits
    assert component_cost(big, 1500) == big * 3 // 2
    assert isinstance(component_cost(big, 1500), int)
    assert component_cost(2**63 + 1, 3) == -((-(2**63 + 1) * 3) // 1000)


def test_cost_is_monotonic_so_in_bound_usage_never_exceeds_the_estimate():
    rng = random.Random(1)
    for _ in range(2000):
        in_price, out_price = rng.randrange(0, 10_000), rng.randrange(0, 40_000)
        input_bytes, cap = rng.randrange(1, 5000), rng.randrange(1, 2000)
        e = estimate_micro_usd(input_bytes, cap, in_price, out_price)
        # any usage within both bounds (mock: ceil(bytes/4) in, <= cap out)
        in_tok, out_tok = rng.randrange(0, input_bytes + 1), rng.randrange(0, cap + 1)
        assert cost_micro_usd(in_tok, out_tok, in_price, out_price) <= e
        assert cost_micro_usd(-(-input_bytes // 4), cap, in_price, out_price) <= e


def test_bigint_range():
    assert fits_bigint(0) and fits_bigint(BIGINT_MAX)
    assert not fits_bigint(BIGINT_MAX + 1) and not fits_bigint(-1)
    assert BIGINT_MAX == 9_223_372_036_854_775_807


@pytest.mark.parametrize(
    ("inp", "out", "expected"),
    [
        (3, 2, 2 + 3),
        (None, 2, None),  # missing
        (3, None, None),
        (BIGINT_MAX + 1, 1, None),  # a count that does not fit is not even multiplied
        (10**30, 10**30, None),
        (3, 9 * 10**18, None),  # counts fit, the cost (1.35e19) does not
        (0, 0, 0),
    ],
)
def test_reported_cost_is_none_when_it_cannot_be_represented(inp, out, expected):
    assert reported_cost_or_none(inp, out, 500, 1500) == expected


def test_a_reported_cost_at_the_edge_of_bigint_is_kept():
    # output 6e18 tokens at 1000 micro/1k = 6e18 micro-USD: fits (< 9.22e18).
    assert reported_cost_or_none(0, 6 * 10**18, 0, 1000) == 6 * 10**18
    assert reported_cost_or_none(0, BIGINT_MAX, 0, 1000) == BIGINT_MAX  # exactly the maximum
    assert reported_cost_or_none(0, BIGINT_MAX, 0, 1001) is None  # one price step beyond it
