import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
import pytest_asyncio
from fastapi import Response
from httpx import AsyncClient
from sqlalchemy import URL, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from src.api import health
from src.config import get_settings
from src.db import get_session
from src.main import app

UNAVAILABLE_BODY = {"status": "unavailable", "detail": "Database check failed"}


def _unreachable_url() -> URL:
    """The real test database's credentials and name, pointed at a port
    nothing listens on (9, discard), so connecting is refused. Real
    credentials make the no-leak assertion meaningful."""
    return make_url(get_settings().test_database_url).set(host="127.0.0.1", port=9)


SessionsOn = Callable[[str | URL], AsyncEngine]


@pytest_asyncio.fixture
async def sessions_on(client: AsyncClient) -> AsyncIterator[SessionsOn]:
    """Call it with a database URL and the app's sessions for the rest of
    the test use their own engine on that URL, which it returns. A broken
    or cancelled connection then cannot spoil the shared test transaction
    that the client fixture otherwise hands to every request."""
    engines: list[AsyncEngine] = []

    def use(database_url: str | URL) -> AsyncEngine:
        engine = create_async_engine(database_url)
        engines.append(engine)

        async def override_get_session() -> AsyncIterator[AsyncSession]:
            async with AsyncSession(engine) as session:
                yield session

        app.dependency_overrides[get_session] = override_get_session
        return engine

    previous = app.dependency_overrides[get_session]
    yield use
    app.dependency_overrides[get_session] = previous
    for engine in engines:
        await engine.dispose()


async def test_health_returns_ok_without_authentication(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["cache-control"] == "no-store"


async def test_health_ignores_an_invalid_bearer_token(client: AsyncClient) -> None:
    response = await client.get("/health", headers={"Authorization": "Bearer not-a-token"})

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_health_hands_its_connection_back_before_responding(sessions_on: SessionsOn, client: AsyncClient) -> None:
    engine = sessions_on(get_settings().test_database_url)

    response = await client.get("/health")

    # A monitor polling every few seconds must not keep a connection
    # checked out between polls.
    assert response.status_code == 200
    assert engine.pool.checkedout() == 0  # type: ignore[attr-defined]


async def test_health_returns_503_without_internal_detail_when_the_database_is_unreachable(
    sessions_on: SessionsOn,
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    url = _unreachable_url()
    sessions_on(url)

    with caplog.at_level(logging.WARNING, logger=health.__name__):
        response = await client.get("/health")

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE_BODY
    assert response.headers["cache-control"] == "no-store"
    internals = [url.host, str(url.port), url.username, url.password, url.database, "Error"]
    for internal in filter(None, internals):
        assert internal not in response.text
    assert "Health check failed: " in caplog.text
    for secret in filter(None, [url.password, url.host, url.database]):
        assert secret not in caplog.text


async def test_health_returns_503_when_the_database_does_not_exist(
    sessions_on: SessionsOn, client: AsyncClient
) -> None:
    # The server is up but refuses the connection. The driver raises this
    # while connecting, before SQLAlchemy can wrap it in its own exception.
    sessions_on(make_url(get_settings().test_database_url).set(database="health_probe_missing_db"))

    response = await client.get("/health")

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE_BODY


class FreezableProxy:
    """A TCP proxy to the test database that can stop forwarding.

    Frozen, it holds everything in both directions while keeping the
    connections open, which is how a stalled server or network path looks
    to the driver. There is no error, just no answer. Thawed, it delivers
    what it held, as a server that recovers would answer. pg_sleep cannot
    show this, because a sleeping server still answers the driver's cancel
    request at once."""

    def __init__(self, host: str, port: int) -> None:
        self.target = (host, port)
        self._thawed = asyncio.Event()
        self._thawed.set()
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: list[asyncio.StreamWriter] = []

    def freeze(self) -> None:
        self._thawed.clear()

    def thaw(self) -> None:
        self._thawed.set()

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return int(self._server.sockets[0].getsockname()[1])

    async def _handle(self, client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
        server_reader, server_writer = await asyncio.open_connection(*self.target)
        self._writers += [client_writer, server_writer]
        for source, sink in ((client_reader, server_writer), (server_reader, client_writer)):
            task = asyncio.create_task(self._pipe(source, sink))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _pipe(self, source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        try:
            with contextlib.suppress(ConnectionError):
                while data := await source.read(65536):
                    await self._thawed.wait()
                    sink.write(data)
                    await sink.drain()
        finally:
            # Passes a close on, as a direct connection would. The server
            # answers a cancel request only by closing the connection.
            sink.close()

    async def close(self) -> None:
        """Resets every connection at once. A graceful close would wait on
        the peers, and Server.wait_closed() is skipped for the same reason,
        because it waits for every accepted connection to finish."""
        self.thaw()
        if self._server is not None:
            self._server.close()
        for writer in self._writers:
            writer.transport.abort()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.sleep(0)


@pytest_asyncio.fixture
async def proxy() -> AsyncIterator[FreezableProxy]:
    url = make_url(get_settings().test_database_url)
    running = FreezableProxy(url.host or "127.0.0.1", url.port or 5432)
    yield running
    await running.close()


async def test_health_answers_on_time_when_the_database_stops_responding_mid_connection(
    proxy: FreezableProxy,
    sessions_on: SessionsOn,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The first requests open and pool working connections. Then the
    # database goes silent on them. Each probe times out, and nothing may
    # wait on the silent connection, or the 503 arrives after the monitor
    # has given up and the connection stays checked out.
    port = await proxy.start()
    engine = sessions_on(make_url(get_settings().test_database_url).set(host="127.0.0.1", port=port))
    warm = await asyncio.gather(*(client.get("/health") for _ in range(3)))
    assert [r.status_code for r in warm] == [200, 200, 200]
    proxy.freeze()

    # The short timeout covers only the frozen phase, where no probe can
    # finish however long it waits, so every one of them times out whatever
    # the machine's speed. The recovery check below runs with the real
    # timeout, because every pooled connection was aborted and it has to
    # open a new one through the proxy, which can take most of 0.2 s.
    with monkeypatch.context() as frozen_phase:
        frozen_phase.setattr(health, "HEALTH_CHECK_TIMEOUT_SECONDS", 0.2)
        try:
            # Several monitors polling at once, then one more poll after them.
            started = time.monotonic()
            overlapping = await asyncio.wait_for(asyncio.gather(*(client.get("/health") for _ in range(3))), timeout=3)
            follow_up = await asyncio.wait_for(client.get("/health"), timeout=3)
            elapsed = time.monotonic() - started
            # Still frozen. Every timed-out probe has let go of its connection.
            if health._unwinding:
                await asyncio.wait(set(health._unwinding), timeout=2)
            unwinding_while_frozen = len(health._unwinding)
            checked_out_while_frozen = engine.pool.checkedout()  # type: ignore[attr-defined]
        finally:
            proxy.thaw()

    for response in [*overlapping, follow_up]:
        assert response.status_code == 503
        assert response.json() == UNAVAILABLE_BODY
    assert elapsed < 2
    assert unwinding_while_frozen == 0
    assert checked_out_while_frozen == 0
    # Once the database answers again, so does the health check.
    assert (await client.get("/health")).status_code == 200


async def test_health_returns_503_when_the_database_answers_too_slowly(
    sessions_on: SessionsOn, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real statement on the real test database that outlasts the timeout.
    # The first request opens and pools the connection, so the timeout below
    # cancels a query already running on the server, not a cold connect.
    sessions_on(get_settings().test_database_url)
    assert (await client.get("/health")).status_code == 200
    monkeypatch.setattr(health, "HEALTH_CHECK_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(health, "HEALTH_PROBE", text("SELECT pg_sleep(5)"))

    response = await client.get("/health")

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE_BODY


async def test_stopping_a_finished_probe_leaves_its_pooled_connection_working() -> None:
    # A request can be cancelled just after its probe finished, before it
    # wakes from the wait. The probe's connection is back in the pool by
    # then and may already serve another request, so stopping the probe
    # must not terminate it.
    engine = create_async_engine(get_settings().test_database_url, pool_size=1, max_overflow=0)
    try:
        probe = health._Probe(engine)
        task = asyncio.create_task(probe.run())
        await task

        health._stop(probe, task)
        # A cancel can also land after the connection went back to the pool
        # but before the task is marked done, when only the probe's own
        # reset keeps abort away from it.
        probe.abort()

        async with AsyncSession(engine) as session:
            assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await engine.dispose()


async def test_a_probe_stuck_closing_its_session_can_still_be_aborted(
    proxy: FreezableProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The database can go silent after answering SELECT 1 but before the
    # session's closing ROLLBACK returns. The probe must still be abortable
    # there, or it keeps a pooled connection until the OS gives up on TCP.
    class FreezeAfterQuery(AsyncSession):
        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            result = await super().execute(*args, **kwargs)
            proxy.freeze()
            return result

    monkeypatch.setattr(health, "AsyncSession", FreezeAfterQuery)
    port = await proxy.start()
    engine = create_async_engine(make_url(get_settings().test_database_url).set(host="127.0.0.1", port=port))
    probe = health._Probe(engine)
    task = asyncio.create_task(probe.run())
    try:
        # Long enough for the query to finish and the ROLLBACK to be sent.
        await asyncio.sleep(0.5)
        assert not task.done()

        health._stop(probe, task)

        await asyncio.wait({task}, timeout=1)
        assert task.done()
        assert engine.pool.checkedout() == 0  # type: ignore[attr-defined]
    finally:
        proxy.thaw()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()


async def test_a_health_request_cancelled_mid_check_aborts_its_probe(proxy: FreezableProxy) -> None:
    # A request can be cancelled while it waits for the probe (a server
    # shutting down, a timeout in front of the route). The probe task must
    # not be left behind on a silent connection, unreferenced and holding a
    # pooled connection, with any error it ends in never retrieved.
    port = await proxy.start()
    engine = create_async_engine(make_url(get_settings().test_database_url).set(host="127.0.0.1", port=port))
    probes: set[asyncio.Task[object]] = set()
    try:
        async with AsyncSession(engine) as session:
            # Opens and pools a working connection before the database goes
            # silent, so the probe below is stuck mid-query, not connecting.
            assert await health.health(Response(), session) == health.HealthResponse(status="ok")
            proxy.freeze()
            before = asyncio.all_tasks()
            request = asyncio.create_task(health.health(Response(), session))
            # Long enough for the probe to send its query, far short of the
            # check's own timeout, so the request is still waiting.
            await asyncio.sleep(0.3)
            probes = {task for task in asyncio.all_tasks() - before if task is not request}
            assert len(probes) == 1 and not request.done()

            request.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await request

            # Still frozen, so only an aborted connection lets the probe end.
            await asyncio.wait(probes, timeout=1)
            assert all(probe.done() for probe in probes)
            assert not health._unwinding
            assert engine.pool.checkedout() == 0  # type: ignore[attr-defined]
    finally:
        proxy.thaw()
        for probe in probes:
            probe.cancel()
        await asyncio.gather(*probes, return_exceptions=True)
        await engine.dispose()
