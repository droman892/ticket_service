"""A request-body size cap on every route, enforced before the body is read.

FastAPI reads and parses a request body completely before the route
function or any dependency runs, and a multipart upload is spooled to a
temporary file first. A size check inside a route therefore refuses an
oversized body only after the server has received all of it, and an
unauthenticated client could make the server read any amount of JSON on
`POST /auth/login`. This middleware wraps the body stream instead, so a
request with a Content-Length over its limit is refused before any of the
body is read, and a body without one (chunked) is cut off as soon as it
passes the limit.

A route that never reads its body (`GET /health`, a 404, a 405, an endpoint
with no body parameter) never reaches that check. Its answer would go out
normally, and the server would then read and discard the whole unread body
to keep the connection open for the next request. So any response that
starts while the request body is still unread, in whole or in part, carries
`connection: close`, and the server closes the connection instead of
draining it. That includes the 500 for an unhandled error, which this
middleware sends itself because Starlette sends its own from outside every
user middleware. Refusing every declared length over the largest route limit
was rejected because it does not cover chunked bodies, and a route that
reads nothing would still drain up to that limit.

Every route gets DEFAULT_BODY_LIMIT. A route that needs more declares it on
its endpoint with `@body_limit(...)`. The middleware looks the limit up
when the body is first read. By then the router has matched the request and
stored the endpoint in `scope["endpoint"]`, so the limit always belongs to
the route that will handle the request, and no path string is repeated.
Matching the routes again from inside the middleware was rejected because
FastAPI's included routers match through private internals. If a future
framework version stopped setting the key, every route would fall back to
the smaller default, which fails safe and breaks the import tests loudly.
"""

import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


@dataclass(frozen=True)
class BodyLimit:
    max_bytes: int
    detail: str


# The JSON bodies this API accepts are a few hundred bytes. 1 MB leaves a
# wide margin for any of them and still bounds what an anonymous client can
# make the server read and parse.
DEFAULT_BODY_LIMIT = BodyLimit(max_bytes=1024 * 1024, detail="Request body exceeds the 1 MB limit")

_MARKER = "__body_limit__"

_Endpoint = TypeVar("_Endpoint", bound=Callable[..., Any])


def body_limit(max_bytes: int, detail: str) -> Callable[[_Endpoint], _Endpoint]:
    """Give one route a body limit other than the default. The endpoint
    function is returned unchanged apart from the marker, so the decorator
    works above or below the router's own."""

    def mark(endpoint: _Endpoint) -> _Endpoint:
        setattr(endpoint, _MARKER, BodyLimit(max_bytes, detail))
        return endpoint

    return mark


def _limit_for(scope: Scope, default: BodyLimit) -> BodyLimit:
    limit = getattr(scope.get("endpoint"), _MARKER, None)
    return limit if isinstance(limit, BodyLimit) else default


class _BodyTooLarge(Exception):
    pass


class BodySizeLimit:
    def __init__(self, app: ASGIApp, *, default: BodyLimit = DEFAULT_BODY_LIMIT) -> None:
        self.app = app
        self.default = default

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit: BodyLimit | None = None
        received = 0
        # The limit that was passed, once one is. Only then is a 413 owed.
        exceeded: BodyLimit | None = None
        response_started = False
        # Whether the server may still hold request body bytes. It stays
        # True until the app has read the final chunk.
        body_unread = _has_body(scope)

        async def limited_receive() -> Message:
            nonlocal limit, received, exceeded, body_unread
            if exceeded is not None:
                # An app that ignores the failed read and asks again must not
                # pull any more of the oversized body from the server.
                raise _BodyTooLarge
            if limit is None:
                # The first read happens after routing, so the endpoint is
                # known. A declared length over the limit is refused here,
                # before a single byte of the body is pulled from the server.
                limit = _limit_for(scope, self.default)
                declared = _content_length(scope)
                if declared is not None and declared > limit.max_bytes:
                    exceeded = limit
                    raise _BodyTooLarge
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit.max_bytes:
                    exceeded = limit
                    raise _BodyTooLarge
                if not message.get("more_body", False):
                    body_unread = False
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            # Once the limit is passed, the app may still try to answer
            # (FastAPI turns a failed body read into a 400). An answer that
            # begins after that point is dropped so the caller gets the 413
            # below instead. A response that had already started is sent in
            # full, because its status line is gone and dropping the rest
            # would leave the client with a truncated or hanging response.
            if exceeded is not None and not response_started:
                return
            if message["type"] == "http.response.start":
                response_started = True
                if body_unread:
                    # Kept alive, the server would read and discard the rest
                    # of the body after this response, however large it is.
                    # Any Connection header the app set is replaced, because
                    # two that disagree leave the client free to reuse a
                    # connection the server is closing.
                    headers = [
                        (name, value) for name, value in message.get("headers", []) if name.lower() != b"connection"
                    ]
                    message = {**message, "headers": [*headers, (b"connection", b"close")]}
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception as exc:
            # Only the failure this middleware caused is absorbed. Anything
            # else, or anything after a response began, must still surface.
            if exceeded is not None and not response_started and not _caused_by_limit(exc):
                # The 413 is still owed, and the unrelated error is raised
                # after it so the server logs it.
                await _send_413(exceeded, scope, receive, send)
                raise
            if exceeded is None or response_started:
                if body_unread and not response_started:
                    # Starlette's own 500 is sent from outside this
                    # middleware, so it would skip guarded_send and leave the
                    # connection open to be drained. This 500 goes out
                    # through the outer send instead, which tells Starlette a
                    # response has started, so it sends nothing more and
                    # still re-raises for the server to log. The body is the
                    # same plain text Starlette sends and never a traceback.
                    # The original error is the one re-raised even if this
                    # send fails, so the log names the real cause. An app-level
                    # 500 handler or debug page is bypassed for these requests
                    # only, and the app registers neither.
                    server_error = PlainTextResponse(
                        "Internal Server Error", status_code=500, headers={"connection": "close"}
                    )
                    with contextlib.suppress(Exception):
                        await server_error(scope, receive, send)
                raise
        if exceeded is not None and not response_started:
            await _send_413(exceeded, scope, receive, send)


async def _send_413(exceeded: BodyLimit, scope: Scope, receive: Receive, send: Send) -> None:
    # The rest of the body is still unread on the connection, and a chunked
    # one has no declared end. Reusing the connection would mean reading all
    # of it first, the very cost the limit exists to avoid, so the 413 tells
    # server and client to close it.
    response = JSONResponse({"detail": exceeded.detail}, status_code=413, headers={"connection": "close"})
    await response(scope, receive, send)


def _caused_by_limit(exc: BaseException) -> bool:
    """Whether the exception is the limit's own, directly, as the cause or
    context of what the app raised instead (FastAPI, for example, re-raises a
    failed body read as its own error), or inside an exception group that a
    task group raised."""
    seen: set[int] = set()
    pending: list[BaseException] = [exc]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, _BodyTooLarge):
            return True
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        pending.extend(linked for linked in (current.__cause__, current.__context__) if linked is not None)
    return False


def _has_body(scope: Scope) -> bool:
    """Whether the request declares a body. Without Content-Length or
    Transfer-Encoding an HTTP/1.1 request has none."""
    if any(name == b"transfer-encoding" for name, _ in scope.get("headers", [])):
        return True
    declared = _content_length(scope)
    return declared is not None and declared > 0


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None  # malformed, so the server rejects it
    return None
