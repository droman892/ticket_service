"""A route that crashes before reading its body.

Starlette's 500 for an unhandled exception is sent by its outermost
middleware, outside BodySizeLimit, so without help it would not carry
`connection: close`. The server would then read and discard the unread
body, which for a chunked request has no declared end. These tests run the
full middleware stack under a real server, because the point is what goes
over the wire and what the server logs.
"""

import asyncio
import socket
from collections.abc import AsyncIterator

import pytest
import uvicorn
from fastapi import FastAPI
from starlette.types import Message

from src.api.body_limit import BodySizeLimit

READ_TIMEOUT_SECONDS = 5


def _crashing_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(BodySizeLimit)

    @app.post("/crash")
    async def crash() -> None:
        raise RuntimeError("route bug before the body was read")

    return app


@pytest.fixture
async def server_port() -> AsyncIterator[int]:
    # The socket is bound here, so its port is known at once, and a client
    # that connects before the server starts accepting waits in the backlog.
    listener = socket.create_server(("127.0.0.1", 0))
    # log_config=None keeps the test's logging setup, so the server's error
    # log reaches caplog.
    server = uvicorn.Server(uvicorn.Config(_crashing_app(), log_config=None, lifespan="off"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        yield listener.getsockname()[1]
    finally:
        server.should_exit = True
        await task
        listener.close()


async def test_a_crash_before_the_body_is_read_sends_one_500_that_closes_the_connection(
    server_port: int, caplog: pytest.LogCaptureFixture
) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", server_port)
    try:
        # A chunked body that is never finished, as a client streaming an
        # unbounded upload would send it.
        writer.write(
            b"POST /crash HTTP/1.1\r\nHost: test\r\nTransfer-Encoding: chunked\r\n\r\n10\r\n" + b"x" * 16 + b"\r\n"
        )
        await writer.drain()

        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), READ_TIMEOUT_SECONDS)
        assert head.startswith(b"HTTP/1.1 500 ")
        assert b"\r\nconnection: close\r\n" in head.lower()

        # The server closes instead of waiting for the rest of the body, so
        # the read ends. Nothing follows the one JSON body.
        rest = await asyncio.wait_for(reader.read(), READ_TIMEOUT_SECONDS)
        assert rest == b'{"detail":"Internal server error"}'
    finally:
        writer.close()

    assert any(
        record.exc_info is not None and isinstance(record.exc_info[1], RuntimeError) for record in caplog.records
    )


async def test_the_crash_is_still_raised_to_the_server_after_the_single_500() -> None:
    # Driven at the ASGI level to count the messages exactly. The server
    # logs the traceback only because the exception still escapes the app.
    sent: list[Message] = []

    async def receive() -> Message:
        raise AssertionError("the body must not be read")

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/crash",
        "raw_path": b"/crash",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test"), (b"content-length", b"1000000")],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }

    with pytest.raises(RuntimeError, match="route bug"):
        await _crashing_app()(scope, receive, send)

    starts = [message for message in sent if message["type"] == "http.response.start"]
    assert [start["status"] for start in starts] == [500]
    assert (b"connection", b"close") in starts[0]["headers"]
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    assert body == b'{"detail":"Internal server error"}'
