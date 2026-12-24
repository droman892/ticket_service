"""The structured request log (requirements.md §4, Observability) and the
JSON 500 that shares its request id."""

import io
import json
import logging
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.types import Receive, Scope, Send

from src.api.request_log import RequestLog
from src.core.logging import JsonFormatter, configure_logging
from src.main import app
from src.models import Role, User
from src.repositories import ticket_repository

LogLines = Callable[[], list[dict[str, Any]]]


@pytest.fixture
def json_logs() -> Iterator[LogLines]:
    """Every record under the app's loggers, formatted by the production
    formatter at the moment it is logged, as parsed JSON objects."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    app_logger = logging.getLogger("src")
    previous_level = app_logger.level
    app_logger.addHandler(handler)
    app_logger.setLevel(logging.INFO)
    yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    app_logger.removeHandler(handler)
    app_logger.setLevel(previous_level)


def test_startup_logging_writes_json_lines_to_stdout_and_silences_the_server_access_log(
    capsys: pytest.CaptureFixture[str],
) -> None:
    names = ("", "uvicorn", "uvicorn.error", "uvicorn.access")
    saved = {
        name: (logging.getLogger(name).handlers[:], logging.getLogger(name).level, logging.getLogger(name).propagate)
        for name in names
    }
    access_disabled = logging.getLogger("uvicorn.access").disabled
    error_filters = logging.getLogger("uvicorn.error").filters[:]
    try:
        configure_logging("INFO")
        logging.getLogger("src.anything").info("hello", extra={"rows": 3})
        logging.getLogger("uvicorn.error").info("server started")
        logging.getLogger("uvicorn.access").info("plain access line")
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    finally:
        for name, (handlers, level, propagate) in saved.items():
            logger = logging.getLogger(name)
            logger.handlers, logger.propagate = handlers, propagate
            logger.setLevel(level)
        logging.getLogger("uvicorn.access").disabled = access_disabled
        logging.getLogger("uvicorn.error").filters = error_filters

    assert [(line["logger"], line["message"]) for line in lines] == [
        ("src.anything", "hello"),
        ("uvicorn.error", "server started"),
    ]
    assert lines[0]["rows"] == 3


def _request_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [line for line in lines if line["message"] == "request"]


async def test_an_authenticated_request_logs_one_line_with_its_caller_and_timing(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    json_logs: LogLines,
) -> None:
    agent = await make_user(username="agent1")

    response = await client.get("/tickets?customer=Acme", headers=auth_headers(agent))

    [line] = _request_lines(json_logs())
    assert line["method"] == "GET"
    # The path only. The query string can hold customer names.
    assert line["path"] == "/tickets"
    assert line["status"] == 200
    assert line["user_id"] == agent.id
    assert line["role"] == "agent"
    assert isinstance(line["duration_ms"], float)
    assert line["level"] == "INFO"
    assert line["request_id"] == response.headers["x-request-id"]


async def test_an_unauthenticated_request_is_logged_without_a_user(client: AsyncClient, json_logs: LogLines) -> None:
    await client.get("/tickets")

    [line] = _request_lines(json_logs())
    assert line["status"] == 401
    assert line["user_id"] is None
    assert line["role"] is None


async def test_a_login_never_puts_the_password_or_token_in_the_log(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], json_logs: LogLines
) -> None:
    await make_user(username="agent1", password="a-distinctive-password")

    response = await client.post("/auth/login", json={"username": "agent1", "password": "a-distinctive-password"})

    text = json.dumps(json_logs())
    assert "a-distinctive-password" not in text
    assert response.json()["access_token"] not in text


async def test_a_plain_request_id_from_a_proxy_is_kept_and_anything_else_replaced(
    client: AsyncClient, json_logs: LogLines
) -> None:
    kept = await client.get("/tickets", headers={"X-Request-ID": "edge-7f3a.1"})
    replaced = await client.get("/tickets", headers={"X-Request-ID": 'bad"id\nwith-injection'})

    assert kept.headers["x-request-id"] == "edge-7f3a.1"
    assert replaced.headers["x-request-id"] != 'bad"id\nwith-injection'
    assert len(replaced.headers["x-request-id"]) == 32
    assert [line["request_id"] for line in _request_lines(json_logs())] == [
        "edge-7f3a.1",
        replaced.headers["x-request-id"],
    ]


async def test_an_import_logs_its_row_counts(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    json_logs: LogLines,
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    content = b"ticket_id,customer,priority,status,hours\n111111111,Acme,low,new,1.5\nbad,Acme,low,new,1.5\n"

    response = await client.post(
        "/tickets/import", files={"file": ("t.csv", content, "text/csv")}, headers=auth_headers(admin)
    )

    [line] = [line for line in json_logs() if line["message"] == "CSV import finished"]
    assert {key: line[key] for key in ("mode", "total", "inserted", "updated", "skipped")} == {
        "mode": "create",
        "total": 2,
        "inserted": 1,
        "updated": 0,
        "skipped": 1,
    }
    assert line["request_id"] == response.headers["x-request-id"]
    # Row errors quote values from the file, so they stay out of the log.
    # The random hex request ID is left out because it can contain "bad".
    assert "bad" not in json.dumps({key: value for key, value in line.items() if key != "request_id"})


async def test_an_unhandled_error_is_a_json_500_whose_request_id_finds_the_logged_traceback(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    json_logs: LogLines,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("summary query bug")

    monkeypatch.setattr(ticket_repository, "get_summary", broken)
    agent = await make_user(username="agent1")

    # The client fixture installed the test database session. This second
    # client only stops httpx re-raising the app's error, which Starlette
    # re-raises after sending the 500 so the server can log it.
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as raw_client:
        response = await raw_client.get("/tickets/summary", headers=auth_headers(agent))

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}
    assert "summary query bug" not in response.text
    request_id = response.headers["x-request-id"]
    lines = json_logs()
    [error] = [line for line in lines if line["message"] == "Unhandled error"]
    assert error["level"] == "ERROR"
    assert error["request_id"] == request_id
    assert "RuntimeError: summary query bug" in error["exception"]
    [request] = _request_lines(lines)
    assert request["status"] == 500
    assert request["request_id"] == request_id


async def test_the_server_does_not_log_an_unhandled_error_a_second_time(capsys: pytest.CaptureFixture[str]) -> None:
    # Starlette re-raises the error after sending the 500, and Uvicorn then
    # logs it on "uvicorn.error" (uvicorn/protocols/http/h11_impl.py,
    # run_asgi). The request log has already recorded it with the request
    # id, so the server's copy is dropped. Any other server error is kept.
    async def crash(scope: Scope, receive: Receive, send: Send) -> None:
        raise RuntimeError("route bug")

    names = ("", "uvicorn", "uvicorn.error", "uvicorn.access")
    saved = {
        name: (
            logging.getLogger(name).handlers[:],
            logging.getLogger(name).filters[:],
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
        )
        for name in names
    }
    access_disabled = logging.getLogger("uvicorn.access").disabled
    try:
        configure_logging("INFO")
        transport = ASGITransport(app=RequestLog(crash))
        async with AsyncClient(transport=transport, base_url="http://test") as raw_client:
            with pytest.raises(RuntimeError) as raised:
                await raw_client.get("/anything")
        # What Uvicorn does with the error the app raised.
        logging.getLogger("uvicorn.error").error("Exception in ASGI application\n", exc_info=raised.value)
        try:
            raise ValueError("server bug")
        except ValueError as other:
            logging.getLogger("uvicorn.error").error("Exception in ASGI application\n", exc_info=other)
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    finally:
        for name, (handlers, filters, level, propagate) in saved.items():
            logger = logging.getLogger(name)
            logger.handlers, logger.filters, logger.propagate = handlers, filters, propagate
            logger.setLevel(level)
        logging.getLogger("uvicorn.access").disabled = access_disabled

    errors = [line for line in lines if "exception" in line]
    assert [(line["logger"], line["exception"].splitlines()[-1]) for line in errors] == [
        ("src.api.request_log", "RuntimeError: route bug"),
        ("uvicorn.error", "ValueError: server bug"),
    ]
    assert errors[0]["request_id"]
