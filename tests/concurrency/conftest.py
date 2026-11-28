"""Fixtures for tests where two requests really run at the same time.

The rest of the suite runs each test inside one rolled-back transaction,
which is fast and isolated but cannot show a race: every request shares a
single connection, so nothing is ever concurrent. Here each request gets
its own session and connection, data is committed for real, and every
table is emptied afterwards.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.api.deps import get_email_sender
from src.config import get_settings
from src.core.security import hash_password
from src.db import get_session
from src.main import app
from src.models import Role, User

_EMPTY_ALL_TABLES = text(
    "TRUNCATE ticket_resolutions, password_reset_tokens, tickets, users RESTART IDENTITY CASCADE"
)


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(get_settings().test_database_url, pool_size=5)
    # Emptied before as well as after, so a run interrupted before its
    # teardown can't leave rows that break the next one.
    async with engine.begin() as connection:
        await connection.execute(_EMPTY_ALL_TABLES)
    yield engine
    async with engine.begin() as connection:
        await connection.execute(_EMPTY_ALL_TABLES)
    await engine.dispose()


@pytest.fixture
def session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def live_client(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncClient]:
    """Like the main client fixture, but each request opens its own session,
    as it does in production."""

    async def override_get_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_email_sender] = lambda: (lambda to, subject, body: None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_email_sender, None)


@pytest.fixture
def make_committed_user(session_factory: async_sessionmaker[AsyncSession]) -> Callable[..., Awaitable[User]]:
    async def _make(*, username: str, role: Role = Role.AGENT, password: str = "password123") -> User:
        async with session_factory() as session:
            user = User(
                username=username, email=f"{username}@example.com", password_hash=hash_password(password), role=role
            )
            session.add(user)
            await session.commit()
            return user

    return _make


def overlap(
    target: Callable[..., Awaitable[Any]], *, after: bool = False, parties: int = 2, timeout: float = 1.0
) -> Callable[..., Awaitable[Any]]:
    """Wraps target so each call waits until `parties` calls have reached
    it, or until `timeout` passes, before running it.

    Placed just after a request has read the row it is about to change,
    this forces the classic race: both requests have read the same old
    state before either writes. If the code under test locks the row on
    read, the second request blocks inside its read and never arrives, so
    the first waits out the timeout and proceeds alone, which is exactly
    the serialized behavior the lock should produce.

    With after=True the wait happens once target has returned instead, for
    when target is the read itself.
    """
    arrived = 0
    everyone_here = asyncio.Event()

    async def wait_for_everyone() -> None:
        nonlocal arrived
        arrived += 1
        if arrived >= parties:
            everyone_here.set()
        try:
            await asyncio.wait_for(everyone_here.wait(), timeout)
        except TimeoutError:
            pass

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        if not after:
            await wait_for_everyone()
        result = await target(*args, **kwargs)
        if after:
            await wait_for_everyone()
        return result

    return wrapper
