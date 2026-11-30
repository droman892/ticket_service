import logging
from collections.abc import AsyncIterator, Callable

import pytest
import pytest_asyncio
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


@pytest_asyncio.fixture
async def sessions_on(client: AsyncClient) -> AsyncIterator[Callable[[str | URL], None]]:
    """Call it with a database URL and the app's sessions for the rest of
    the test use their own engine on that URL. A broken or cancelled
    connection then cannot spoil the shared test transaction that the
    client fixture otherwise hands to every request."""
    engines: list[AsyncEngine] = []

    def use(database_url: str | URL) -> None:
        engine = create_async_engine(database_url)
        engines.append(engine)

        async def override_get_session() -> AsyncIterator[AsyncSession]:
            async with AsyncSession(engine) as session:
                yield session

        app.dependency_overrides[get_session] = override_get_session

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


async def test_health_ends_its_transaction_before_responding(client: AsyncClient, db_session: AsyncSession) -> None:
    await client.get("/health")

    # The session is not left holding its connection "idle in transaction"
    # until the request is torn down.
    assert not db_session.in_transaction()


async def test_health_returns_503_without_internal_detail_when_the_database_is_unreachable(
    sessions_on: Callable[[str | URL], None],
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
    sessions_on: Callable[[str | URL], None], client: AsyncClient
) -> None:
    # The server is up but refuses the connection. The driver raises this
    # while connecting, before SQLAlchemy can wrap it in its own exception.
    sessions_on(make_url(get_settings().test_database_url).set(database="health_probe_missing_db"))

    response = await client.get("/health")

    assert response.status_code == 503
    assert response.json() == UNAVAILABLE_BODY


async def test_health_returns_503_when_the_database_answers_too_slowly(
    sessions_on: Callable[[str | URL], None], client: AsyncClient, monkeypatch: pytest.MonkeyPatch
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
