from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from alembic import command
from src.api.deps import get_email_sender
from src.config import get_settings
from src.core import security
from src.core.security import create_access_token, hash_password
from src.db import get_session
from src.main import app
from src.models import Role, User


def _alembic_config(database_url: str) -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", database_url)
    return config


@pytest.fixture(scope="session", autouse=True)
def fast_password_hashing() -> Iterator[None]:
    """bcrypt's lowest cost factor for the whole suite. At the production
    factor every make_user call spends ~0.3 s hashing, which dominated the
    suite's run time. Correctness doesn't depend on the factor, and the
    one test that needs a slow hash (tests/concurrency/test_event_loop.py)
    raises it for itself."""
    original = security.BCRYPT_ROUNDS
    security.BCRYPT_ROUNDS = 4
    yield
    security.BCRYPT_ROUNDS = original


@pytest.fixture(scope="session", autouse=True)
def apply_migrations() -> None:
    """Run real Alembic migrations against the test DB once per test session.

    This proves the migration files themselves are correct (not just the
    current model definitions), matching FR/Phase 1's "migration applies
    cleanly" requirement.
    """
    settings = get_settings()
    config = _alembic_config(settings.test_database_url)
    command.upgrade(config, "head")
    yield
    command.downgrade(config, "base")


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    """One test = one transaction, rolled back afterward.

    Every test sees a clean, migrated schema without re-running migrations
    or truncating tables between tests.
    """
    settings = get_settings()
    engine = create_async_engine(settings.test_database_url)
    async with engine.connect() as connection:
        transaction = await connection.begin()
        # expire_on_commit=False matches src/db.py's real session factory:
        # without it, a service-layer commit() (create_ticket, create_user,
        # ...) would expire every other object already loaded in this same
        # shared test session — e.g. a helper-created `agent` — and a plain
        # attribute access on one afterward would try an implicit lazy-load
        # outside the async context and crash with MissingGreenlet.
        session = AsyncSession(
            bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        try:
            yield session
        finally:
            await session.close()
            await transaction.rollback()
    await engine.dispose()


@dataclass
class SentEmail:
    to: str
    subject: str
    body: str


@pytest.fixture
def outbox() -> list[SentEmail]:
    """Every email the app tried to send during the test, in order. The
    client fixture routes the app's email sender here, so no test ever
    opens a real SMTP connection."""
    return []


@pytest_asyncio.fixture
async def client(db_session: AsyncSession, outbox: list[SentEmail]) -> AsyncIterator[AsyncClient]:
    """An HTTP client for the app, sharing db_session's transaction — so a
    row a test creates directly via the ORM is visible to the request, and
    a row a request creates is visible back in the test, all rolled back
    together.

    Uses httpx.AsyncClient over Starlette's TestClient deliberately:
    TestClient can run the ASGI app in a different event loop than the
    test itself, which breaks an asyncpg connection (bound to the loop
    that created it). AsyncClient with ASGITransport runs everything in
    this test's own event loop.
    """

    async def override_get_session() -> AsyncIterator[AsyncSession]:
        yield db_session

    def override_get_email_sender() -> Callable[[str, str, str], None]:
        return lambda to, subject, body: outbox.append(SentEmail(to, subject, body))

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_email_sender] = override_get_email_sender
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_email_sender, None)


@pytest.fixture
def make_user(db_session: AsyncSession) -> Callable[..., Awaitable[User]]:
    """Factory fixture: await make_user(username=..., role=..., ...) as many
    times as a test needs, each call flushed (visible to the same test's
    requests via the client fixture) but rolled back at teardown like
    everything else in db_session."""

    async def _make_user(
        *,
        username: str = "user",
        email: str | None = None,
        password: str = "password123",
        role: Role = Role.AGENT,
        is_active: bool = True,
    ) -> User:
        user = User(
            username=username,
            email=email or f"{username}@example.com",
            password_hash=hash_password(password),
            role=role,
            is_active=is_active,
        )
        db_session.add(user)
        await db_session.flush()
        return user

    return _make_user


@pytest.fixture
def auth_headers() -> Callable[[User], dict[str, str]]:
    def _headers(user: User) -> dict[str, str]:
        token = create_access_token(
            user_id=user.id, role=user.role.value, token_version=user.token_version, settings=get_settings()
        )
        return {"Authorization": f"Bearer {token}"}

    return _headers
