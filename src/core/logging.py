"""Structured (JSON) logs, one object per line, for a log collector to parse.

Every record logged while a request is being handled carries that request's
id, so an error line can be matched to the request line that reports its
status and latency. The caller's user id and role join the request line once
authentication has run (requirements.md §4, Observability).

Nothing here logs request bodies, query strings, headers or tokens. Those
are where passwords, reset codes and bearer tokens travel.
"""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

# One mutable dict per request, created by the request-log middleware. A
# dict rather than separate variables, because a dependency that adds the
# user to it may run in a copied context, and a copied context still points
# at the same dict, while a value set on the variable itself would be lost.
request_context: ContextVar[dict[str, Any] | None] = ContextVar("request_context", default=None)

# Attributes every LogRecord has. Anything else on a record came from the
# caller's `extra=` and is written out as its own field. color_message is
# the server's copy of its message with terminal colour codes, noise in JSON.
_STANDARD_ATTRIBUTES = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName", "color_message"}


_LOGGED_MARKER = "_ticket_service_logged"


def mark_logged(exc: BaseException) -> None:
    """Records that this exception has been logged with its request id, so
    the server's own log of the same exception can be dropped."""
    try:
        setattr(exc, _LOGGED_MARKER, True)
    except AttributeError:
        # An exception type without instance attributes is simply logged
        # twice, which loses nothing.
        pass


class _DropAlreadyLogged(logging.Filter):
    """Drops a server record whose exception the request log has already
    logged. Every other server record, including errors the app never saw,
    is kept."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not getattr(exc, _LOGGED_MARKER, False)


def bind_user(user_id: int, role: str) -> None:
    """Adds the authenticated caller to the current request's log line."""
    context = request_context.get()
    if context is not None:
        context["user_id"] = user_id
        context["role"] = role


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        context = request_context.get()
        if context is not None:
            entry["request_id"] = context["request_id"]
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRIBUTES and not key.startswith("_"):
                entry[key] = value
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        # default=str, so an unexpected value type degrades to its text
        # instead of the log call itself raising.
        return json.dumps(entry, default=str)


def configure_logging(level: str) -> None:
    """Sends every log record to stdout as JSON, where a container runtime
    collects it. Called at application startup, not on import, so the test
    suite keeps pytest's own log capture."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)

    # The server's own messages (startup, unhandled-error tracebacks) go
    # through the same handler, so the whole stream is JSON. Its access log
    # is switched off because the request-log middleware writes a richer
    # line for every request.
    for name in ("uvicorn", "uvicorn.error"):
        server_logger = logging.getLogger(name)
        server_logger.handlers = [handler]
        server_logger.propagate = False
    logging.getLogger("uvicorn.access").disabled = True
    # Uvicorn logs every error the app raises on "uvicorn.error", including
    # those the request log has already recorded with their request id.
    # Replaced rather than added to, so a second call doesn't stack filters.
    logging.getLogger("uvicorn.error").filters = [_DropAlreadyLogged()]
