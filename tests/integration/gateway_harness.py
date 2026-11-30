"""Shared test harness: N real gateway processes (uvicorn, real HTTP) on one PostgreSQL.

Used by the idempotency process tests and the budget stress test. Each process runs
`tests.integration.gateway_launcher` (test-only; the provider is injected, the production mock
is untouched). Nothing here is production code.

Every wait is bounded and fails with a message. `close()` kills and reaps every process that
was started, and is safe to call after a partial `start()`.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from tests.conftest import REPO_ROOT

STARTUP_SECONDS = 30
STEP_SECONDS = 20  # default for each single wait in `wait_until`


def call_lines(path: Path) -> int:
    """Number of provider calls recorded in an O_APPEND call log (one line per call)."""
    return len(path.read_text().splitlines()) if path.exists() else 0


def tail(path: Path, size: int = 600) -> str:
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - size))
        return f.read().decode("utf-8", errors="replace").strip()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Gateways:
    """`count` real gateway processes on free ports. Nothing starts until `start()`.

    `extra_env` is added to the (otherwise minimal, from-scratch) environment of every process;
    `config_dir` is the gateway's LLMGW_CONFIG_DIR (default: the repo's example config).
    """

    def __init__(
        self,
        pg,
        tmp_path: Path,
        *,
        count: int = 2,
        config_dir: Path | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> None:
        self.pg = pg
        self.tmp = tmp_path
        self.count = count
        self.config_dir = config_dir or REPO_ROOT / "config"
        self.extra_env = dict(extra_env or {})
        self.call_log = tmp_path / "provider-calls.log"
        self.release = tmp_path / "release"
        self.procs: list[tuple[subprocess.Popen, Path, Path, int]] = []
        self.urls: list[str] = []

    def start(self) -> None:
        """Start every process. Each is recorded in `procs` the moment it exists, so if a later
        start fails, `close()` (the caller's `finally`) still kills the earlier ones."""
        for i in range(self.count):
            self._start(i)
            self.urls.append(f"http://127.0.0.1:{self.procs[-1][3]}")

    def _start(self, i: int) -> None:
        port = _free_port()
        env = {
            "PATH": os.environ["PATH"],
            "LLMGW_DATABASE_URL": self.pg.runtime,
            "LLMGW_CONFIG_DIR": str(self.config_dir),
            "LLMGW_HOST": "127.0.0.1",
            "LLMGW_PORT": str(port),
            "LLMGW_LOG_LEVEL": "WARNING",
            "GATE_CALL_LOG": str(self.call_log),
            "GATE_RELEASE_FILE": str(self.release),
            **self.extra_env,
        }
        out, err = self.tmp / f"gw{i}.out", self.tmp / f"gw{i}.err"
        with open(out, "wb") as o, open(err, "wb") as e:
            proc = subprocess.Popen(
                [sys.executable, "-m", "tests.integration.gateway_launcher"],
                cwd=REPO_ROOT, env=env, stdin=subprocess.DEVNULL, stdout=o, stderr=e,
            )  # fmt: skip
        self.procs.append((proc, out, err, port))

    def wait_ready(self) -> None:
        deadline = time.monotonic() + STARTUP_SECONDS
        for (proc, _out, err, _port), url in zip(self.procs, self.urls, strict=True):
            while True:
                if proc.poll() is not None:
                    pytest.fail(f"gateway exited early (code {proc.returncode}): {tail(err)!r}")
                try:
                    if httpx.get(f"{url}/readyz", timeout=2).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                if time.monotonic() > deadline:
                    pytest.fail(f"gateway at {url} not ready after {STARTUP_SECONDS}s: {tail(err)!r}")
                time.sleep(0.1)

    def exited(self) -> list[str]:
        """Descriptions of processes that are no longer running (empty = all alive)."""
        return [
            f"gateway {i} exited with code {proc.returncode}: {tail(err)!r}"
            for i, (proc, _o, err, _p) in enumerate(self.procs)
            if proc.poll() is not None
        ]

    def close(self) -> None:
        for proc, *_ in self.procs:
            if proc.poll() is None:
                proc.kill()
        for proc, *_ in self.procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL cannot be ignored
                pass

    def calls(self) -> int:
        return call_lines(self.call_log)

    def wait_until(self, what: str, done, seconds: float = STEP_SECONDS) -> None:
        deadline = time.monotonic() + seconds
        while not done():
            dead = self.exited()
            if dead:
                pytest.fail(f"while waiting for {what}: {dead[0]}")
            if time.monotonic() > deadline:
                pytest.fail(f"timed out after {seconds}s waiting for {what}")
            time.sleep(0.02)
