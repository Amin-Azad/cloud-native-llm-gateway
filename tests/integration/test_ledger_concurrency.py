"""Concurrent settlement and lock ordering, with TWO independent OS processes (CLAUDE.md).

Each worker is `tests/integration/settle_worker.py`: its own interpreter, its own connection
pool, the runtime role. They are released together by a go-file so their transactions truly
overlap. The 50-request budget race across gateway processes belongs to Prompt 1.7.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from tests.conftest import REPO_ROOT
from tests.integration.conftest import RETAIL_APP, RETAIL_TENANT
from tests.integration.ledger_support import (
    counter_mismatches,
    counters,
    current_period,
    request_row,
    seed_reserved_request,
)

# Every wait in this harness is bounded and fails the test with a message (cleanup guarantees:
# see the run_workers docstring).
# Observed: one two-process test takes 0.8-1.9 s, the whole file about 6 s. The deadline is a
# generous multiple of that, not a tuned value.
RUN_DEADLINE = 30  # seconds for ONE run_workers call: startup, readiness and the work itself
WORKER_GO_TIMEOUT = 20  # a worker that is never released gives up and exits non-zero
POLL = 0.02
TAIL_BYTES = 800


def _tail(path, size: int = TAIL_BYTES) -> str:
    """The last bytes of a worker's output file: a bounded read, never a pipe."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - size))
        return f.read().decode("utf-8", errors="replace").strip()


WORKER_COMMAND = [sys.executable, "-m", "tests.integration.settle_worker"]


def run_workers(
    pg,
    tmp_path,
    argvs: list[list[str]],
    extra_env=None,
    *,
    deadline_seconds: float = RUN_DEADLINE,
    worker_command: list[str] = WORKER_COMMAND,
) -> list[dict]:
    """Start one process per argv, wait until all are ready, release them together.

    Workers write stdout/stderr to files in `tmp_path`, not pipes: nothing can fill a pipe
    buffer and block a worker, and diagnostics are a bounded read of a file. One deadline covers
    the whole call.

    Cleanup scope: a `finally` block kills and reaps every worker on the paths the tests below
    demonstrate (readiness timeout, finish timeout, early exit, non-zero exit, assertion or
    other exception in this function). It does NOT run if the test process itself is killed
    abruptly (SIGKILL, power loss). In that case the only protection is each worker's own
    go-file timeout (WORKER_GO_TIMEOUT), which ends a worker that is never released; a worker
    already past that point finishes its short job and exits on its own.
    """
    deadline = time.monotonic() + deadline_seconds
    go = tmp_path / "go"
    env = {
        "PATH": os.environ["PATH"],
        "WORKER_DATABASE_URL": pg.runtime,
        "WORKER_GO_TIMEOUT": str(WORKER_GO_TIMEOUT),
        **(extra_env or {}),
    }
    workers: list[tuple[subprocess.Popen, object, object]] = []

    def fail(message: str) -> None:
        details = "\n".join(
            f"  worker {i}: exit={p.poll()} stdout={_tail(out)!r} stderr={_tail(err)!r}"
            for i, (p, out, err) in enumerate(workers)
        )
        pytest.fail(f"{message}\n{details}", pytrace=False)

    def wait_for(description: str, done) -> None:
        while not done():
            if time.monotonic() > deadline:
                fail(f"timed out after {deadline_seconds}s waiting for {description}")
            time.sleep(POLL)

    try:
        for i, argv in enumerate(argvs):
            out_path, err_path = tmp_path / f"worker{i}.out", tmp_path / f"worker{i}.err"
            with open(out_path, "wb") as out, open(err_path, "wb") as err:
                proc = subprocess.Popen(  # the child keeps its own copies of the files
                    [*worker_command, argv[0], str(go), *argv[1:]],
                    cwd=REPO_ROOT,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=err,
                )
            workers.append((proc, out_path, err_path))

        def ready() -> bool:
            for i, (p, out, _err) in enumerate(workers):
                if not _tail(out).startswith("ready"):
                    if p.poll() is not None:
                        fail(f"worker {i} exited with code {p.returncode} before it was ready")
                    return False
            return True

        wait_for("the workers to become ready", ready)
        go.write_text("go")
        wait_for("the workers to finish", lambda: all(p.poll() is not None for p, _, _ in workers))

        results = []
        for i, (p, out, _err) in enumerate(workers):
            if p.returncode != 0:
                fail(f"worker {i} failed with exit code {p.returncode} (stderr has exception types only)")
            lines = _tail(out, 4096).splitlines()
            results.append(json.loads(lines[-1]))
        return results
    finally:
        for p, _out, _err in workers:
            if p.poll() is None:
                p.kill()
            try:
                p.wait(timeout=5)  # reap: no zombie, no leftover worker holding a connection
            except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL cannot be ignored
                pass


def test_the_same_settle_in_two_processes_moves_the_counters_once(pg, insert_key, tmp_path):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    period = current_period(pg)
    rid = seed_reserved_request(pg, key, RETAIL_TENANT, RETAIL_APP, period, 392)
    argv = ["settle", rid, RETAIL_TENANT, period.isoformat(), "392", "4", "10"]
    results = run_workers(pg, tmp_path, [argv, argv])
    # Both report the committed truth: one applied it, the other read it back.
    assert results == [{"state": "settled", "confirmed": True}] * 2
    expected = 2 + 15  # ceil(4*500/1000) + ceil(10*1500/1000)
    assert request_row(pg, rid)["settled_micro_usd"] == expected
    assert counters(pg, RETAIL_TENANT) == {
        "reserved": 0,
        "settled": expected,  # once, not twice
        "uncertain": 0,
        "limit": 5_000_000,
    }
    assert counter_mismatches(pg) == []


@pytest.mark.parametrize("round_", range(3))
def test_a_racing_settle_and_unknown_resolve_to_exactly_one_final_state(
    pg, insert_key, tmp_path, round_
):
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    period = current_period(pg)
    rid = seed_reserved_request(pg, key, RETAIL_TENANT, RETAIL_APP, period, 392)
    settle = ["settle", rid, RETAIL_TENANT, period.isoformat(), "392", "4", "10"]
    unknown = ["unknown", rid, RETAIL_TENANT, period.isoformat(), "392"]
    a, b = run_workers(pg, tmp_path, [settle, unknown])
    final = request_row(pg, rid)["state"]
    assert final in {"settled", "unknown"}
    assert a["state"] == b["state"] == final  # both processes agree with the database
    assert a["confirmed"] and b["confirmed"]
    c = counters(pg, RETAIL_TENANT)
    assert c["reserved"] == 0
    assert (c["settled"], c["uncertain"]) == ((17, 0) if final == "settled" else (0, 392))
    assert counter_mismatches(pg) == []


def test_reserve_and_settle_from_two_processes_never_deadlock_or_miscount(
    pg, insert_key, tmp_path
):
    """Reserve and settle both take the period row first, then the request row. A reversed
    order in either would deadlock here; a deadlock would surface as `errors` (PostgreSQL
    aborts one transaction, the ledger reports it as unavailable)."""
    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    argv = ["cycle", RETAIL_TENANT, RETAIL_APP, key.key_id, "40"]
    results = run_workers(
        pg, tmp_path, [argv, argv], extra_env={"WORKER_BUDGET_LIMIT": "5000000"}
    )
    for r in results:
        assert r.get("errors", 0) == 0, r
        assert r.get("budget_exceeded", 0) == 0, r  # the budget is ample: every cycle ran
    ran = sum(v for r in results for k, v in r.items() if k.endswith(":True"))
    assert ran == 80  # every settle / release / unknown confirmed
    assert counter_mismatches(pg) == []
    assert counters(pg, RETAIL_TENANT)["reserved"] == 0  # nothing left in flight


# --------------------------------------------------------------------------- the harness itself
# The helpers above must fail a test, not hang it, and leave no worker behind. These use tiny
# stub workers (`python -c`) so each failure path takes about a second. A stub gets
# argv = [mode, go_file, ...]; it records its pid next to the go-file.

STUB_PRELUDE = (
    "import os, sys, time, pathlib\n"
    "pathlib.Path(sys.argv[2] + '.pid' + str(os.getpid())).write_text(str(os.getpid()))\n"
)
STUB_NEVER_READY = STUB_PRELUDE + "time.sleep(600)\n"
STUB_EXITS_EARLY = STUB_PRELUDE + "sys.stderr.write('boom-type'); sys.exit(3)\n"
STUB_NEVER_FINISHES = (
    STUB_PRELUDE
    + "print('ready', flush=True)\n"
    + "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.01)\n"
    + "time.sleep(600)\n"
)
STUB_FAILS_AFTER_GO = (
    STUB_PRELUDE
    + "print('ready', flush=True)\n"
    + "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(0.01)\n"
    + "sys.stderr.write('ValueError'); sys.exit(5)\n"
)
HARNESS_DEADLINE = 1.5


def stub_pids(tmp_path) -> list[int]:
    return [int(p.read_text()) for p in sorted(tmp_path.glob("go.pid*"))]


def assert_reaped(pids: list[int]) -> None:
    """Gone from the process table: not running and not a zombie (kill(pid, 0) succeeds for
    a zombie, so this also proves the parent waited on it)."""
    assert pids, "the stub never recorded a pid"
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def run_stubs(tmp_path, script: str, count: int = 2):
    from types import SimpleNamespace

    return run_workers(
        SimpleNamespace(runtime="unused"),
        tmp_path,
        [["stub"] for _ in range(count)],
        deadline_seconds=HARNESS_DEADLINE,
        worker_command=[sys.executable, "-c", script],
    )


@pytest.mark.parametrize(
    ("script", "message"),
    [
        (STUB_NEVER_READY, "timed out after 1.5s waiting for the workers to become ready"),
        (STUB_NEVER_FINISHES, "timed out after 1.5s waiting for the workers to finish"),
        (STUB_EXITS_EARLY, "exited with code 3 before it was ready"),
        (STUB_FAILS_AFTER_GO, "failed with exit code 5"),
    ],
)
def test_a_stuck_or_failing_worker_fails_the_test_fast_and_is_reaped(tmp_path, script, message):
    started = time.monotonic()
    with pytest.raises(pytest.fail.Exception) as info:
        run_stubs(tmp_path, script)
    assert time.monotonic() - started < HARNESS_DEADLINE + 5  # bounded, never a hang
    assert message in str(info.value)
    assert_reaped(stub_pids(tmp_path))  # killed AND waited on, whichever path failed


def test_a_failing_worker_leaves_its_bounded_stderr_in_the_failure_message(tmp_path):
    with pytest.raises(pytest.fail.Exception) as info:
        run_stubs(tmp_path, STUB_FAILS_AFTER_GO, count=1)
    assert "ValueError" in str(info.value)


def test_a_worker_that_is_never_released_gives_up_by_itself(pg):
    """The go-file wait is bounded in the worker too, so a crashed parent leaves no orphan
    spinning forever."""
    env = {
        "PATH": os.environ["PATH"],
        "WORKER_DATABASE_URL": pg.runtime,
        "WORKER_GO_TIMEOUT": "1",
    }
    done = subprocess.run(  # the go-file path below is never created
        [*WORKER_COMMAND, "settle", "/nonexistent/go", "x", "x", "x", "1", "1", "1"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert done.returncode != 0
    assert "never released" in done.stderr


def test_a_worker_blocked_on_a_lock_gives_up_instead_of_waiting_forever(pg, insert_key, tmp_path):
    """The workers run with a lock_timeout. Hold the period row's lock in another session:
    the worker's settle cannot get it, so after its retries it reports an UNCONFIRMED result
    (the reservation stays as it is) instead of hanging."""
    import psycopg

    key = insert_key(RETAIL_APP, RETAIL_TENANT)
    period = current_period(pg)
    rid = seed_reserved_request(pg, key, RETAIL_TENANT, RETAIL_APP, period, 392)
    argv = ["settle", rid, RETAIL_TENANT, period.isoformat(), "392", "4", "10"]
    with psycopg.connect(pg.migration, connect_timeout=5) as holder:
        holder.execute(
            "SELECT 1 FROM llm_gateway.budget_periods WHERE tenant_id = %s "
            "AND period_start = %s FOR UPDATE",
            (RETAIL_TENANT, period),
        )
        started = time.monotonic()
        (result,) = run_workers(
            pg, tmp_path, [argv], extra_env={"WORKER_LOCK_TIMEOUT_MS": "300"}, deadline_seconds=20
        )
        elapsed = time.monotonic() - started
        holder.rollback()
    assert result == {"state": "reserved", "confirmed": False}
    assert elapsed < 15
    assert request_row(pg, rid)["state"] == "reserved"  # untouched, never refunded
    assert counters(pg, RETAIL_TENANT)["reserved"] == 392
