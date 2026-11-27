"""Structured JSON logging that never carries prompt text, output text or credentials.

Two layers of protection:
1. Sensitive keys (input, output, authorization, ...) are replaced with "[REDACTED]".
2. Every string value, including stdlib/uvicorn/psycopg messages, is scrubbed for
   connection-string passwords, `password=` pairs, bearer tokens and gateway API keys.
Request bodies and query strings are never logged.
"""

from __future__ import annotations

import logging
import re
import sys
import time
from typing import IO, Any

import structlog
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REDACTED = "[REDACTED]"

SENSITIVE_KEYS = frozenset(
    {
        "input", "output", "prompt", "text", "content", "messages", "body",
        "authorization", "api_key", "x-api-key", "cookie", "set-cookie",
        "token", "secret", "password",
        "database_url", "dsn", "conninfo",
    }
)

_SCRUBBERS: list[tuple[re.Pattern[str], str]] = [
    # scheme://user:password@host  ->  scheme://user:[REDACTED]@host
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^:/@\s]*:)[^@\s]+@", re.I), rf"\1{REDACTED}@"),
    (re.compile(r"(\bpassword\s*=\s*)('[^']*'|\S+)", re.I), rf"\1{REDACTED}"),
    (re.compile(r"(\bBearer\s+)\S+", re.I), rf"\1{REDACTED}"),
    (re.compile(r"\blgw_[A-Za-z0-9]+_[A-Za-z0-9_-]+"), REDACTED),
]


def scrub(value: str) -> str:
    for pattern, replacement in _SCRUBBERS:
        value = pattern.sub(replacement, value)
    return value


def _redact(value: Any, key: str | None = None) -> Any:
    if key is not None and key.lower() in SENSITIVE_KEYS:
        return REDACTED
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {k: _redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value]
    return value


def redact_processor(_logger: Any, _method: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    return {k: _redact(v, k) for k, v in event_dict.items()}


def _drop_exception_details(
    _logger: Any, _method: str, event_dict: dict[str, Any]
) -> dict[str, Any]:
    # Exception messages and tracebacks can contain request data or connection details.
    # Keep only the exception type.
    exc_info = event_dict.pop("exc_info", None)
    event_dict.pop("exception", None)
    event_dict.pop("stack", None)
    exc: BaseException | None = None
    if isinstance(exc_info, BaseException):
        exc = exc_info
    elif isinstance(exc_info, tuple):  # stdlib records (uvicorn, psycopg): (type, value, tb)
        exc = exc_info[1] if len(exc_info) > 1 else None
    elif exc_info:  # structlog `exc_info=True` / log.exception(): the exception being handled
        exc = sys.exc_info()[1]
    if exc is not None:
        event_dict.setdefault("error_type", type(exc).__name__)
    return event_dict


def configure_logging(level: str = "INFO", stream: IO[str] | None = None) -> None:
    """Route structlog and stdlib logging (uvicorn, psycopg) through one JSON formatter."""
    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    structlog.configure(
        processors=[
            *shared,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            _drop_exception_details,
            redact_processor,
            structlog.processors.JSONRenderer(),
        ],
    )
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(formatter)
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers[:] = []
        lg.propagate = True
    logging.getLogger("uvicorn.access").disabled = True  # replaced by RequestLogMiddleware


UNMATCHED_ROUTE = "(unmatched)"
_STANDARD_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def _route_label(scope: Scope) -> str:
    """The matched route template (e.g. /v1/generate), never the client's raw path.

    Starlette sets scope["route"] once routing matched. Unmatched requests (404s, scans)
    get a fixed placeholder, so client-controlled path text cannot reach the logs.
    """
    route_path = getattr(scope.get("route"), "path", None)
    return route_path if isinstance(route_path, str) else UNMATCHED_ROUTE


def _method_label(scope: Scope) -> str:
    # Servers accept arbitrary method tokens, so log only the standard verbs.
    method = scope.get("method")
    return method if method in _STANDARD_METHODS else "OTHER"


class RequestLogMiddleware:
    """Logs one line per request (method, route template, status, duration), contains crashes.

    Unhandled exceptions become a generic 500 with only the exception type logged, so
    exception messages never reach logs or clients. Raw paths, query strings, headers and
    bodies are never logged.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.log = structlog.get_logger("llm_gateway.http")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status = 500
        started = False

        async def send_wrapper(message: Message) -> None:
            nonlocal status, started
            if message["type"] == "http.response.start":
                status = message["status"]
                started = True
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:  # noqa: BLE001 - deliberate: contain and log the type only
            self.log.error(
                "unhandled_error", error_type=type(exc).__name__, route=_route_label(scope)
            )
            status = 500
            if not started:
                await send(
                    {
                        "type": "http.response.start",
                        "status": 500,
                        "headers": [(b"content-type", b"application/json")],
                    }
                )
                await send(
                    {
                        "type": "http.response.body",
                        "body": b'{"error":{"code":"internal_error",'
                        b'"message":"Unexpected gateway error"}}',
                    }
                )
        finally:
            self.log.info(
                "http_request",
                method=_method_label(scope),
                route=_route_label(scope),
                status=status,
                duration_ms=round((time.perf_counter() - start) * 1000, 1),
            )
