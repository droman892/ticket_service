from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from httpx import AsyncClient
from starlette.types import Message, Receive, Scope, Send

from src.api.body_limit import BodyLimit, BodySizeLimit, _BodyTooLarge
from src.models import Role, User

ONE_MB = 1024 * 1024
DEFAULT_LIMIT_ERROR = {"detail": "Request body exceeds the 1 MB limit"}


def _oversized_login_body() -> bytes:
    # Valid JSON, so only the size can be the reason it is refused.
    return b'{"username": "agent1", "password": "' + b"x" * (2 * ONE_MB) + b'"}'


async def test_an_oversized_login_body_is_refused_with_413(client: AsyncClient) -> None:
    response = await client.post(
        "/auth/login", content=_oversized_login_body(), headers={"Content-Type": "application/json"}
    )

    assert response.status_code == 413
    assert response.json() == DEFAULT_LIMIT_ERROR


async def test_an_oversized_login_body_without_a_declared_length_is_cut_off(client: AsyncClient) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        body = _oversized_login_body()
        for start in range(0, len(body), 64 * 1024):
            yield body[start : start + 64 * 1024]

    response = await client.post("/auth/login", content=chunks(), headers={"Content-Type": "application/json"})

    assert response.status_code == 413
    assert response.json() == DEFAULT_LIMIT_ERROR


async def test_a_normal_login_is_not_affected_by_the_limit(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]]
) -> None:
    await make_user(username="agent1", password="correct-password")

    response = await client.post("/auth/login", json={"username": "agent1", "password": "correct-password"})

    assert response.status_code == 200


async def test_a_body_the_import_allows_is_refused_by_any_other_route(client: AsyncClient) -> None:
    # 2 MB is over the default limit and well under the import's 5 MB.
    files = {"file": ("tickets.csv", b"1" * (2 * ONE_MB), "text/csv")}

    imported = await client.post("/tickets/import", files=files)
    created = await client.post("/tickets", files=files)

    # No token, so the import answers 401 once it has read the body. The
    # size limit let it through.
    assert imported.status_code == 401
    assert created.status_code == 413
    assert created.json() == DEFAULT_LIMIT_ERROR


async def test_the_import_still_accepts_a_file_of_exactly_its_limit(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    content = b"ticket_id,customer,priority,status,hours\n111111111,Acme,low,new,1.5\n"
    # The csv reader skips blank lines, so the padding adds size, not rows.
    content += b"\n" * (5 * ONE_MB - len(content))

    response = await client.post(
        "/tickets/import", files={"file": ("big.csv", content, "text/csv")}, headers=auth_headers(admin)
    )

    assert response.status_code == 200
    assert response.json() == {"total": 1, "inserted": 1, "updated": 0, "skipped": 0, "errors": []}


# The tests below drive the middleware directly with a tiny ASGI app, to
# see exactly which reads happen and which messages reach the server.

SMALL = BodyLimit(max_bytes=10, detail="too big")


def _scope(*, content_length: int | None = None) -> Scope:
    headers = [] if content_length is None else [(b"content-length", str(content_length).encode())]
    return {"type": "http", "method": "POST", "path": "/", "headers": headers}


def _chunked_receive(chunks: list[bytes], reads: list[int]) -> Receive:
    async def receive() -> Message:
        reads.append(1)
        body = chunks.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(chunks)}

    return receive


async def test_a_declared_length_over_the_limit_is_refused_without_reading_the_body() -> None:
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await receive()

    reads: list[int] = []
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    middleware = BodySizeLimit(app, default=SMALL)
    await middleware(_scope(content_length=11), _chunked_receive([b"x" * 11], reads), send)

    assert reads == []
    assert sent[0]["status"] == 413
    assert sent[1]["body"] == b'{"detail":"too big"}'


async def test_a_response_already_started_is_sent_in_full_when_the_body_then_passes_the_limit() -> None:
    # An app that answers while it still reads the request, and handles the
    # failed read itself. Its headers have gone out, so a 413 is no longer
    # possible, and the rest of its response must still reach the client.
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        try:
            while (await receive()).get("more_body"):
                pass
        except Exception:  # noqa: S110 (the app under test chooses to carry on)
            pass
        await send({"type": "http.response.body", "body": b"done", "more_body": False})

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    middleware = BodySizeLimit(app, default=SMALL)
    await middleware(_scope(), _chunked_receive([b"x" * 8, b"x" * 8, b"x" * 8], []), send)

    assert sent == [
        {"type": "http.response.start", "status": 200, "headers": []},
        {"type": "http.response.body", "body": b"done", "more_body": False},
    ]


async def test_an_answer_begun_after_the_limit_was_passed_is_replaced_by_413() -> None:
    # FastAPI turns a failed body read into its own 400. That answer must
    # not reach the client, because the 413 explains what went wrong.
    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        try:
            while (await receive()).get("more_body"):
                pass
        except Exception:
            await send({"type": "http.response.start", "status": 400, "headers": []})
            await send({"type": "http.response.body", "body": b"bad", "more_body": False})

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    middleware = BodySizeLimit(app, default=SMALL)
    await middleware(_scope(), _chunked_receive([b"x" * 8, b"x" * 8], []), send)

    assert [message.get("status") for message in sent] == [413, None]
    assert sent[1]["body"] == b'{"detail":"too big"}'


async def _discard(message: Message) -> None:
    pass


async def _keep_reading(scope: Scope, receive: Receive, send: Send) -> None:
    # An app that ignores the failed read and asks for more body three
    # more times, as a careless handler or a retry loop might.
    for _ in range(4):
        try:
            await receive()
        except Exception:  # noqa: S112 (the app under test chooses to carry on)
            continue


async def test_no_read_reaches_the_server_after_the_limit_was_passed_mid_stream() -> None:
    reads: list[int] = []

    middleware = BodySizeLimit(_keep_reading, default=SMALL)
    await middleware(_scope(), _chunked_receive([b"x" * 8, b"x" * 8, b"x" * 8, b"x" * 8], reads), _discard)

    # The second chunk passes the limit. Every read after it fails at once.
    assert len(reads) == 2


async def test_no_read_reaches_the_server_after_a_declared_length_was_refused() -> None:
    reads: list[int] = []

    middleware = BodySizeLimit(_keep_reading, default=SMALL)
    await middleware(_scope(content_length=11), _chunked_receive([b"x" * 11], reads), _discard)

    assert reads == []


async def test_a_413_sent_before_the_body_was_read_closes_the_connection() -> None:
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    middleware = BodySizeLimit(_keep_reading, default=SMALL)
    await middleware(_scope(content_length=11), _chunked_receive([b"x" * 11], []), send)

    assert sent[0]["status"] == 413
    assert (b"connection", b"close") in sent[0]["headers"]


async def test_a_413_sent_mid_stream_closes_the_connection() -> None:
    # The rest of a chunked body is still on the wire and has no declared
    # end. Keeping the connection open would mean reading all of it.
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    middleware = BodySizeLimit(_keep_reading, default=SMALL)
    await middleware(_scope(), _chunked_receive([b"x" * 8, b"x" * 8, b"x" * 8], []), send)

    assert sent[0]["status"] == 413
    assert (b"connection", b"close") in sent[0]["headers"]


# A route that never reads its body, such as GET /health, a 404 or a 405,
# would otherwise answer with the connection kept alive, and the server
# would then read and discard the whole unread body before the next request.


def _headers_scope(headers: list[tuple[bytes, bytes]], method: str = "POST") -> Scope:
    return {"type": "http", "method": method, "path": "/", "headers": headers}


async def _answer_without_reading(scope: Scope, receive: Receive, send: Send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"ok", "more_body": False})


async def _read_all_then_answer(scope: Scope, receive: Receive, send: Send) -> None:
    while (await receive()).get("more_body"):
        pass
    await _answer_without_reading(scope, receive, send)


async def _never_called() -> Message:
    raise AssertionError("the body must not be read")


async def _start_message(
    app: Callable[[Scope, Receive, Send], Awaitable[None]], scope: Scope, receive: Receive
) -> Message:
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    await BodySizeLimit(app, default=SMALL)(scope, receive, send)
    return sent[0]


async def test_an_unread_body_with_a_declared_length_closes_the_connection() -> None:
    start = await _start_message(
        _answer_without_reading, _headers_scope([(b"content-length", b"1000000000")]), _never_called
    )

    assert start["status"] == 200
    assert (b"connection", b"close") in start["headers"]


async def test_an_unread_chunked_body_closes_the_connection() -> None:
    start = await _start_message(
        _answer_without_reading, _headers_scope([(b"transfer-encoding", b"chunked")]), _never_called
    )

    assert (b"connection", b"close") in start["headers"]


async def test_a_body_read_only_in_part_closes_the_connection() -> None:
    async def read_once(scope: Scope, receive: Receive, send: Send) -> None:
        await receive()
        await _answer_without_reading(scope, receive, send)

    start = await _start_message(read_once, _scope(content_length=8), _chunked_receive([b"x" * 4, b"x" * 4], []))

    assert (b"connection", b"close") in start["headers"]


async def test_closing_replaces_a_connection_header_the_app_already_set() -> None:
    # Two Connection headers that disagree leave a client or proxy free to
    # keep reusing a connection the server is about to close.
    async def keep_alive_without_reading(scope: Scope, receive: Receive, send: Send) -> None:
        headers = [(b"content-type", b"text/plain"), (b"Connection", b"keep-alive")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})

    start = await _start_message(
        keep_alive_without_reading, _headers_scope([(b"content-length", b"1000000000")]), _never_called
    )

    assert [value for name, value in start["headers"] if name.lower() == b"connection"] == [b"close"]


async def test_a_request_without_a_body_keeps_the_connection_open() -> None:
    start = await _start_message(_answer_without_reading, _headers_scope([], method="GET"), _never_called)

    assert start["headers"] == [(b"content-type", b"text/plain")]


async def test_a_declared_empty_body_keeps_the_connection_open() -> None:
    start = await _start_message(_answer_without_reading, _headers_scope([(b"content-length", b"0")]), _never_called)

    assert start["headers"] == [(b"content-type", b"text/plain")]


async def test_a_body_read_to_the_end_keeps_the_connection_open() -> None:
    start = await _start_message(
        _read_all_then_answer, _scope(content_length=8), _chunked_receive([b"x" * 4, b"x" * 4], [])
    )

    assert start["headers"] == [(b"content-type", b"text/plain")]


async def test_a_404_for_a_request_with_a_body_closes_the_connection(client: AsyncClient) -> None:
    response = await client.post("/no-such-route", content=b"x" * 100)

    assert response.status_code == 404
    assert response.headers["connection"] == "close"


async def test_a_normal_request_keeps_the_connection_open(client: AsyncClient) -> None:
    response = await client.get("/no-such-route")

    assert response.status_code == 404
    assert "connection" not in response.headers


# Paths outside a normal body read.


async def test_a_scope_that_is_not_http_reaches_the_app_with_the_original_receive_and_send() -> None:
    # Lifespan and websocket messages carry no request body, so nothing in
    # them may be counted against a limit or held back.
    seen: list[tuple[str, Receive, Send]] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append((scope["type"], receive, send))

    async def receive() -> Message:
        return {"type": "lifespan.startup"}

    await BodySizeLimit(app, default=SMALL)({"type": "lifespan"}, receive, _discard)

    assert seen == [("lifespan", receive, _discard)]


async def test_a_client_disconnect_is_passed_to_the_app_and_does_not_count_as_body() -> None:
    received: list[Message] = []
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        while True:
            message = await receive()
            received.append(message)
            if message["type"] == "http.disconnect":
                break
        await _answer_without_reading(scope, receive, send)

    messages: list[Message] = [
        {"type": "http.request", "body": b"x" * 8, "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive() -> Message:
        return messages.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    await BodySizeLimit(app, default=SMALL)(_scope(content_length=10), receive, send)

    assert [message["type"] for message in received] == ["http.request", "http.disconnect"]
    # No 413, and the body never finished, so the connection is still closed.
    assert sent[0]["status"] == 200
    assert (b"connection", b"close") in sent[0]["headers"]


async def test_an_error_the_middleware_did_not_cause_propagates_and_nothing_is_sent() -> None:
    # Absorbing it would turn an app crash into a silent empty response
    # instead of the server's 500 and a logged traceback.
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await receive()
        raise RuntimeError("app bug")

    async def send(message: Message) -> None:
        sent.append(message)

    with pytest.raises(RuntimeError, match="app bug"):
        await BodySizeLimit(app, default=SMALL)(_scope(content_length=4), _chunked_receive([b"x" * 4], []), send)

    assert sent == []


async def test_an_unrelated_error_after_the_limit_was_passed_still_propagates_after_the_413() -> None:
    # The 413 is still owed, but an app bug raised on the way out must not
    # vanish with it, or the server logs nothing about it.
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await receive()
        except _BodyTooLarge:
            pass
        raise RuntimeError("app bug")

    async def send(message: Message) -> None:
        sent.append(message)

    with pytest.raises(RuntimeError, match="app bug"):
        await BodySizeLimit(app, default=SMALL)(_scope(content_length=100), _chunked_receive([], []), send)

    assert [message.get("status") for message in sent if message["type"] == "http.response.start"] == [413]


async def test_the_limit_error_is_recognised_inside_an_exception_group() -> None:
    # Task-group code (a streaming response, a future body path) wraps the
    # read error in an ExceptionGroup. An ordinary oversized upload must
    # still end as a plain 413, not as a logged server error.
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        # A task group collects errors from child tasks, so the group it
        # raises has the limit error only in .exceptions, with no context.
        child_errors: list[Exception] = []
        try:
            await receive()
        except _BodyTooLarge as exc:
            child_errors.append(exc)
        raise ExceptionGroup("task group", child_errors)

    async def send(message: Message) -> None:
        sent.append(message)

    await BodySizeLimit(app, default=SMALL)(_scope(content_length=100), _chunked_receive([], []), send)

    assert [message.get("status") for message in sent if message["type"] == "http.response.start"] == [413]


async def test_an_error_after_the_response_started_propagates_even_once_the_limit_was_passed() -> None:
    # The status line is already out, so a 413 can no longer replace it.
    # Swallowing the error would leave the client with a truncated response
    # and no trace of why on the server.
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while (await receive()).get("more_body"):
            pass

    async def send(message: Message) -> None:
        sent.append(message)

    middleware = BodySizeLimit(app, default=SMALL)
    with pytest.raises(_BodyTooLarge):
        await middleware(_scope(), _chunked_receive([b"x" * 8, b"x" * 8], []), send)

    assert [message.get("status") for message in sent] == [200]


async def test_a_malformed_content_length_falls_back_to_counting_the_bytes_read() -> None:
    # A real server refuses such a request before the app sees it. If one
    # got through, the declared length is ignored rather than trusted, and
    # the bytes actually read still enforce the limit.
    reads: list[int] = []
    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    scope = _headers_scope([(b"content-length", b"not-a-number")])
    receive = _chunked_receive([b"x" * 8, b"x" * 8, b"x" * 8], reads)
    await BodySizeLimit(_keep_reading, default=SMALL)(scope, receive, send)

    assert len(reads) == 2
    assert sent[0]["status"] == 413
