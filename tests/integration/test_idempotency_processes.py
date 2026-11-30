"""Concurrent duplicates across independent OS processes, on real PostgreSQL (independent
database connections, at least two gateway processes).

1. Two worker processes (GenerateService + Ledger, the shared worker harness) race on the same keys.
2. Two real gateway processes (uvicorn, real HTTP) get the same request. A test provider blocks
   on a release file, so "request A is inside the provider call" is observed, not assumed.

Every wait is bounded and fails with a message. Processes are killed and reaped in `finally`.
The 50-request budget race is a separate test (`test_budget_stress.py`).
"""

from __future__ import annotations

import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.integration.conftest import RETAIL_APP, RETAIL_TENANT
from tests.integration.gateway_harness import STEP_SECONDS, Gateways
from tests.integration.gateway_harness import call_lines as _call_lines
from tests.integration.ledger_support import all_requests, counter_mismatches, counters
from tests.integration.test_ledger_concurrency import run_workers

WORKER = [sys.executable, "-m", "tests.integration.idempotency_worker"]
KEYS = 10


# --------------------------------------------------------------------------- worker processes


def _run_pair(pg, tmp_path, key, variants, prefix):
    log = tmp_path / "calls.log"
    results = run_workers(
        pg,
        tmp_path,
        [["generate", RETAIL_APP, RETAIL_TENANT, key.key_id, v, str(KEYS), prefix] for v in variants],
        extra_env={"WORKER_CALL_LOG": str(log), "WORKER_PROVIDER_DELAY": "0.15"},
        worker_command=WORKER,
    )
    assert results[0]["pid"] != results[1]["pid"]  # two real processes
    return results, _call_lines(log)


def test_two_processes_sending_the_same_keys_make_exactly_one_provider_call_per_key(
    pg, insert_key, tmp_path
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    results, calls = _run_pair(pg, tmp_path, key, ["x", "x"], "dup")
    a, b = results[0]["results"], results[1]["results"]
    assert len(a) == len(b) == KEYS
    for i, pair in enumerate(zip(a, b, strict=True)):
        assert Counter(p.startswith("ran:") for p in pair) == {True: 1, False: 1}, (i, pair)
        assert "ran:succeeded" in pair
        other = next(p for p in pair if not p.startswith("ran:"))
        assert other in ("replay:reserved", "replay:settled"), (i, pair)  # in flight, or finished
    rows = all_requests(pg)
    assert calls == KEYS  # one provider call per key, from the shared O_APPEND call log
    assert len(rows) == KEYS and {r["state"] for r in rows} == {"settled"}
    assert sorted(r["idempotency_key"] for r in rows) == sorted(f"dup-{i}" for i in range(KEYS))
    assert counter_mismatches(pg) == []
    c = counters(pg, RETAIL_TENANT)
    assert (c["reserved"], c["uncertain"]) == (0, 0) and c["settled"] == sum(
        r["settled_micro_usd"] for r in rows
    )
    print(f"\n[evidence same-payload] provider calls={calls} rows={len(rows)} counters={c}")


def test_two_processes_sending_different_payloads_for_one_key_get_one_success_and_one_reuse(
    pg, insert_key, tmp_path
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    results, calls = _run_pair(pg, tmp_path, key, ["x", "y"], "diff")
    a, b = results[0]["results"], results[1]["results"]
    assert len(a) == len(b) == KEYS
    for i, pair in enumerate(zip(a, b, strict=True)):
        # The only acceptable outcome: one success and one idempotency_key_reused.
        # request_in_progress (or a replay) here would mean the hash was not compared first.
        assert sorted(pair) == ["ran:succeeded", "reused"], (i, pair)
    rows = all_requests(pg)
    assert calls == KEYS and len(rows) == KEYS
    assert counter_mismatches(pg) == []
    print(f"\n[evidence different-payload] provider calls={calls} rows={len(rows)}")


# --------------------------------------------------------------------------- gateway processes


@pytest.fixture
def gateways(pg, tmp_path, insert_key):
    gws = Gateways(pg, tmp_path)  # starts nothing
    try:
        gws.start()
        gws.wait_ready()
        yield gws
    finally:
        gws.close()


BODY = {"model": "mock-small", "input": "Summarise this."}


def _post(url, key, idem, body=BODY):
    headers = {"Authorization": f"Bearer {key.key}", "Idempotency-Key": idem}
    return httpx.post(f"{url}/v1/generate", json=body, headers=headers, timeout=40)


def test_a_duplicate_during_the_provider_call_is_409_then_a_replay_with_one_provider_call(
    gateways, insert_key, pg
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    gw1, gw2 = gateways.urls
    pool = ThreadPoolExecutor(max_workers=2)
    try:
        a = pool.submit(_post, gw1, key, "e2e-1")  # blocks inside the provider on the release file
        gateways.wait_until("request A to reach the provider", lambda: gateways.calls() >= 1)
        (row,) = all_requests(pg)
        assert row["state"] == "reserved" and row["idempotency_key"] == "e2e-1"  # committed

        b = _post(gw2, key, "e2e-1")  # the OTHER process, same key, same payload
        assert b.status_code == 409 and b.json()["error"]["code"] == "request_in_progress"
        assert b.json()["request_id"] == str(row["id"]) and b.json()["replayed"] is True
        assert b.json()["cost"]["state"] == "reserved"
        reused = _post(gw2, key, "e2e-1", {**BODY, "input": "different"})
        assert reused.status_code == 409 and reused.json()["error"]["code"] == "idempotency_key_reused"
        assert gateways.calls() == 1 and not a.done()

        gateways.release.write_text("go")  # let A finish
        first = a.result(timeout=STEP_SECONDS)
        assert first.status_code == 200 and first.json()["replayed"] is False
        assert first.json()["request_id"] == str(row["id"])

        for url in (gw2, gw1):  # C: a replay from either process
            c = _post(url, key, "e2e-1")
            assert c.status_code == 200 and c.json()["replayed"] is True
            assert c.json()["request_id"] == first.json()["request_id"]
            assert c.json()["output"] is None and c.json()["cost"] == first.json()["cost"]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    rows = all_requests(pg)
    assert gateways.calls() == 1 and len(rows) == 1 and rows[0]["state"] == "settled"
    assert counter_mismatches(pg) == []
    print(f"\n[evidence in-flight] provider calls={gateways.calls()} rows={len(rows)} "
          f"counters={counters(pg, RETAIL_TENANT)}")  # fmt: skip


def test_the_same_request_sent_to_two_gateway_processes_at_once_makes_one_provider_call(
    gateways, insert_key, pg
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    rounds = 3
    for n in range(rounds):
        idem = f"e2e-race-{n}"
        gateways.release.unlink(missing_ok=True)  # close the gate for this round
        before = gateways.calls()
        barrier = threading.Barrier(2)

        def send(url, idem=idem, barrier=barrier):
            barrier.wait(timeout=10)  # both requests leave at the same moment
            return _post(url, key, idem)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(send, url) for url in gateways.urls]
            # One request reaches the provider and blocks; the other is answered at once.
            gateways.wait_until(
                "one provider call", lambda before=before: gateways.calls() > before
            )
            gateways.wait_until(
                "the duplicate's answer", lambda futures=futures: any(f.done() for f in futures)
            )
            gateways.release.write_text("go")
            responses = [f.result(timeout=STEP_SECONDS) for f in futures]
        assert sorted(r.status_code for r in responses) == [200, 409], [r.status_code for r in responses]
        loser = next(r for r in responses if r.status_code == 409)
        winner = next(r for r in responses if r.status_code == 200)
        assert loser.json()["error"]["code"] == "request_in_progress"
        assert loser.json()["request_id"] == winner.json()["request_id"]
        assert gateways.calls() == before + 1, "a second provider call was made"
    rows = all_requests(pg)
    assert gateways.calls() == rounds and len(rows) == rounds
    assert {r["state"] for r in rows} == {"settled"}
    assert counter_mismatches(pg) == []
    print(f"\n[evidence simultaneous] rounds={rounds} provider calls={gateways.calls()} "
          f"rows={len(rows)} counters={counters(pg, RETAIL_TENANT)}")  # fmt: skip
