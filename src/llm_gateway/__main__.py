"""Process entry point: `python -m llm_gateway` (the container's CMD).

Startup order:
1. Configure JSON logging first, so nothing (including our own errors) is logged unformatted.
2. Load settings, then the tenant/model configuration.
3. Invalid settings or configuration -> log the value-free error list, exit 2.
4. Any other startup error -> log only its type, exit 1 (no traceback, no message, which could
   contain values).
5. Only then hand over to uvicorn.
"""

from __future__ import annotations

import sys

import structlog
import uvicorn

from llm_gateway.config import ConfigError, load_settings
from llm_gateway.log import configure_logging
from llm_gateway.main import create_app

EXIT_INVALID_CONFIG = 2
EXIT_STARTUP_ERROR = 1


def main() -> int:
    configure_logging("INFO")
    log = structlog.get_logger("llm_gateway")
    try:
        settings = load_settings()
        configure_logging(settings.log_level)
        app = create_app(settings)
    except ConfigError as exc:
        log.error("startup_refused", reason="invalid configuration", errors=exc.errors)
        return EXIT_INVALID_CONFIG
    except Exception as exc:  # noqa: BLE001 - deliberate: never print a traceback with values
        log.error("startup_failed", error_type=type(exc).__name__)
        return EXIT_STARTUP_ERROR

    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_config=None,
        access_log=False,
        server_header=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
