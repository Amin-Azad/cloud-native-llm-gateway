"""TEST-ONLY gateway process: `python -m tests.integration.gateway_launcher`.

Runs the real app (create_app, real uvicorn, real HTTP) with a test provider injected through
`create_app(settings, providers=...)`. Nothing here is production code and the production mock
provider is untouched. Settings come from LLMGW_* environment variables only (the .env file is
never read: `_env_file=None`).

The provider appends ONE LINE per call to GATE_CALL_LOG (O_APPEND), then, if GATE_RELEASE_FILE
is set, waits (bounded) until that file exists. The tests use the call log to know that a request
is inside the provider call (its reservation is committed) and the release file to let it
finish, so no timing assumptions are needed. It never reads the prompt for behaviour.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import uvicorn

from llm_gateway.config import Settings
from llm_gateway.log import configure_logging
from llm_gateway.main import create_app
from llm_gateway.providers import Outcome, ProviderResult

GATE_MAX_SECONDS = 60  # a gate that is never released ends as an `unknown` outcome, not a hang


class GatedLoggedProvider:
    def __init__(self, call_log: str, release_file: str | None) -> None:
        self._call_log = call_log
        self._release = Path(release_file) if release_file else None

    async def generate(self, request):
        fd = os.open(self._call_log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, f"call pid={os.getpid()}\n".encode())
        finally:
            os.close(fd)
        if self._release is not None:
            deadline = time.monotonic() + GATE_MAX_SECONDS
            while not self._release.exists():
                if time.monotonic() > deadline:
                    return ProviderResult(Outcome.UNKNOWN, reason="mock_unknown")
                await asyncio.sleep(0.01)
        return ProviderResult(Outcome.SUCCESS, "ok", 1, 1)


def main() -> None:
    settings = Settings(_env_file=None)
    configure_logging(settings.log_level)
    provider = GatedLoggedProvider(os.environ["GATE_CALL_LOG"], os.environ.get("GATE_RELEASE_FILE"))
    app = create_app(settings, providers={"mock": provider})
    uvicorn.run(
        app, host=settings.host, port=settings.port, log_config=None, access_log=False,
        server_header=False,
    )  # fmt: skip


if __name__ == "__main__":
    main()
