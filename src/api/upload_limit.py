"""A request-body size cap enforced before the body is read.

FastAPI parses a multipart upload completely, spooling it to a temporary
file, before the route function runs. A size check inside the route
therefore refuses an oversized file only after the server has already
received all of it. This middleware sits in front of the route, so a
request with a Content-Length over the limit is refused without reading
the body, and a body without one (chunked) is cut off as soon as it
passes the limit.
"""

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class _BodyTooLarge(Exception):
    pass


class UploadSizeLimit:
    def __init__(self, app: ASGIApp, *, path: str, max_body_bytes: int, detail: str) -> None:
        self.app = app
        self.path = path
        self.max_body_bytes = max_body_bytes
        self.detail = detail

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or _route_path(scope) != self.path:
            await self.app(scope, receive, send)
            return

        declared = _content_length(scope)
        if declared is not None and declared > self.max_body_bytes:
            await self._reject(scope, receive, send)
            return

        received = 0
        exceeded = False
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body_bytes:
                    exceeded = True
                    raise _BodyTooLarge
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            # Once the limit is passed, the app may still try to answer
            # (FastAPI turns a failed body read into a 400). That answer is
            # dropped so the caller gets the 413 below instead.
            if exceeded:
                return
            response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except Exception:
            # Only the failure this middleware caused is absorbed. Anything
            # else, or anything after a response began, must still surface.
            if not exceeded or response_started:
                raise
        if exceeded and not response_started:
            await self._reject(scope, receive, send)

    async def _reject(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse({"detail": self.detail}, status_code=413)
        await response(scope, receive, send)


def _route_path(scope: Scope) -> str:
    """The path the router matches on. Behind `--root-path /api` or a
    mount, scope["path"] includes that prefix ("/api/tickets/import"), and
    an exact comparison against it would silently switch the cap off."""
    path: str = scope["path"]
    root: str = scope.get("root_path", "")
    return path[len(root) :] if root and path.startswith(root) else path


def _content_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None  # malformed: let the server reject it
    return None
