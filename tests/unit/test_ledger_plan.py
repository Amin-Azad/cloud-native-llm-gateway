"""The booking rules of a ledger transition (pure; no database). The SQL around them is
tested on PostgreSQL in tests/integration/test_ledger_*.py."""

from __future__ import annotations

import pytest

from llm_gateway.ledger import BIGINT_MAX, ReportedUsage
from llm_gateway.ledger.store import _Intent, _plan

E, IN_P, OUT_P = 10, 500, 1500


def plan(intent: _Intent):
    return _plan(intent, E, IN_P, OUT_P)


def test_settle_books_the_actual_cost_and_the_usage():
    p = plan(_Intent("settle", 4, 3))
    assert (p.state, p.settled, p.uncertain, p.input_tokens, p.output_tokens) == ("settled", 2 + 5, None, 4, 3)
    assert not p.anomaly and p.breach is None


def test_settle_exactly_at_the_estimate_is_still_a_settlement():
    assert plan(_Intent("settle", 15, 1)).state == "settled"  # cost 8 + 2 == E


def test_a_success_that_costs_more_than_its_reservation_is_never_settled_as_ordinary():
    p = plan(_Intent("settle", 15, 2))  # 8 + 3 = 11 > E
    assert p.state == "unknown" and p.breach == "estimate_exceeded"
    assert (p.uncertain, p.reported_cost, p.anomaly) == (11, 11, True)
    assert p.settled is None and p.input_tokens is None


def test_release_books_nothing_but_the_state():
    p = plan(_Intent("release", error_code="mock_failed"))
    assert (p.state, p.settled, p.uncertain, p.error_code) == ("released", None, None, "mock_failed")


def test_unknown_without_reported_usage_books_exactly_the_estimate():
    p = plan(_Intent("unknown", error_code="timeout"))
    assert (p.state, p.uncertain, p.anomaly, p.breach, p.reported_cost) == ("unknown", E, False, None, None)


@pytest.mark.parametrize(
    ("reported", "booked", "anomaly"),
    [
        (ReportedUsage(3, 2, "output_cap"), E, False),  # cost 5 < E: the estimate is kept
        (ReportedUsage(16, 1, "input_bound"), E, False),  # cost 8 + 2 = 10 == E
        (ReportedUsage(99, 99, "both"), 50 + 149, True),  # cost 199 > E: the cost is booked
    ],
)
def test_over_bound_usage_books_the_larger_of_estimate_and_reported_cost(reported, booked, anomaly):
    p = plan(_Intent("unknown", error_code="adapter_invalid_result", reported=reported))
    assert (p.uncertain, p.anomaly, p.breach) == (booked, anomaly, reported.breach)
    assert (p.reported_input, p.reported_output) == (reported.input_tokens, reported.output_tokens)
    assert p.settled is None and p.input_tokens is None  # never mixed with settled usage


@pytest.mark.parametrize(
    ("reported", "keeps_counts"),
    [
        (ReportedUsage(10**30, 10**30, "both"), False),  # neither count fits bigint
        (ReportedUsage(3, 9 * 10**18, "output_cap"), True),  # counts fit; the cost does not
        (ReportedUsage(BIGINT_MAX + 1, 1, "input_bound"), False),
    ],
)
def test_unrepresentable_usage_books_the_estimate_and_flags_the_anomaly(reported, keeps_counts):
    p = plan(_Intent("unknown", error_code="adapter_invalid_result", reported=reported))
    assert p.uncertain == E  # the original reservation is preserved, never discarded
    assert p.anomaly is True and p.reported_cost is None and p.breach == reported.breach
    assert (p.reported_input is not None) is keeps_counts
