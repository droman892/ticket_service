"""One structured log line per HTTP request (requirements.md §4, Observability).

A pure ASGI middleware rather than Starlette's BaseHTTPMiddleware, because
BaseHTTPMiddleware runs the route in a separate task and buffers the
response, which would interfere with BodySizeLimit's streaming checks. It is
the outermost middleware the app adds, so its timing covers everything the
app does, including the body limit.

The line records the method, path, status, latency, request id, and the
caller's user id and role when the request was authenticated. The query
string is left out because filter values (customer names) can be personal
data, and the body and headers are left out because they carry passwords,
reset codes and bearer tokens.
"""

import logging
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..core.logging import mark_logged, request_context

logger = logging.getLogger(__name__)

REQUEST_ID_HEADER = b"x-request-id"

# A proxy in front of the app may already have assigned an id, and reusing
# it lets one id follow the request through both logs. Only a short, plain
# value is trusted, so a client can't inject quotes or line breaks into the
# log or a header.
_VALID_INCOMING_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def _request_id(scope: Scope) -> str:
    for name, value in scope.get("headers", []):
        if name.lower() == REQUEST_ID_HEADER:
            candidate = value.decode("latin-1")
            if _VALID_INCOMING_ID.fullmatch(candidate):
                return candidate
            break
    return uuid.uuid4().hex


class RequestLog:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _request_id(scope)
        context: dict[str, object] = {"request_id": request_id}
        request_context.set(context)
        status: int | None = None
        started = time.perf_counter()

        async def send_with_request_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(n, v) for n, v in message.get("headers", []) if n.lower() != REQUEST_ID_HEADER]
                message = {**message, "headers": [*headers, (REQUEST_ID_HEADER, request_id.encode("latin-1"))]}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception as exc:
            # The server error handler answers 500 after this re-raises.
            # Logged here, not in that handler, because the handler is
            # skipped when a response has already started.
            status = status or 500
            logger.exception("Unhandled error")
            # Starlette re-raises the error after its 500 so the server can
            # log it. This record carries the request id, so the server's
            # copy is dropped (configure_logging).
            mark_logged(exc)
            raise
        finally:
            logger.info(
                "request",
                extra={
                    "method": scope["method"],
                    "path": scope["path"],
                    "status": status,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    "user_id": context.get("user_id"),
                    "role": context.get("role"),
                },
            )
