import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from alembic import command
from src.api.deps import get_email_sender
from src.api.rate_limit import RateLimits
from src.config import get_settings
from src.core import security
from src.core.security import create_access_token, hash_password
from src.db import get_session
from src.main import app
from src.models import Role, User


def _alembic_config(database_url: str) -> Config:
    config = Config("alembic.ini")
    # Escaped for configparser, as alembic/env.py does.
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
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


# Any fixed bigint works as long as nothing else on the test database takes
# an advisory lock with the same key. This one is "tkt_test" read as ASCII
# bytes, which keeps it recognisable in pg_locks (objid holds the low 32 bits).
TEST_DB_LOCK_KEY = 0x746B745F74657374
# Long enough for another full suite run to finish, short enough that a
# leftover process holding the lock produces an error instead of a hang.
TEST_DB_LOCK_TIMEOUT_SECONDS = 300.0
TEST_DB_LOCK_POLL_SECONDS = 1.5


async def _try_lock(connection: asyncpg.Connection) -> bool:
    return bool(await connection.fetchval("SELECT pg_try_advisory_lock($1)", TEST_DB_LOCK_KEY))


async def _close(connection: asyncpg.Connection, *, unlock: bool) -> None:
    try:
        if unlock:
            await connection.execute("SELECT pg_advisory_unlock($1)", TEST_DB_LOCK_KEY)
    finally:
        await connection.close()


def _announce(config: pytest.Config, message: str) -> None:
    """Show a line live during fixture setup. pytest captures at the file
    descriptor level by default, so even sys.__stderr__ ends up in the
    captured output and appears only if a test fails."""
    capture = config.pluginmanager.get_plugin("capturemanager")
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if capture is None or reporter is None:
        return
    with capture.global_and_fixture_disabled():
        reporter.write_line(message)


@pytest.fixture(scope="session", autouse=True)
def test_db_lock(pytestconfig: pytest.Config) -> Iterator[None]:
    """Hold a PostgreSQL advisory lock on the test database for the whole
    session, so two pytest runs can't share it. Without this, the second
    run's apply_migrations upgrade and the first run's downgrade drop each
    other's tables mid-run.

    The lock belongs to one dedicated asyncpg connection that sits idle on a
    private event loop for the session. A session-scoped async fixture would
    tie the connection to one pytest-asyncio loop, and every test here runs
    on its own function-scoped loop. The private loop is never set as the
    current loop and never runs between calls, so Alembic's asyncio.run in
    apply_migrations and the test loops don't see it.

    If that connection dies mid-session (server restart, network drop),
    PostgreSQL releases the lock with it and another run could start. That
    is accepted, because this guards against accidental overlap, not a
    hostile second run.
    """
    if not get_settings().test_database_url:
        # The setting is optional for the app, so a missing one is caught
        # here with a clear message instead of an obscure URL parse error.
        pytest.fail("TEST_DATABASE_URL is not set. See .env.example.", pytrace=False)
    url = make_url(get_settings().test_database_url).set(drivername="postgresql")
    loop = asyncio.new_event_loop()
    try:
        connection = loop.run_until_complete(asyncpg.connect(url.render_as_string(hide_password=False)))
        locked = False
        try:
            deadline = time.monotonic() + TEST_DB_LOCK_TIMEOUT_SECONDS
            announced = False
            while not (locked := loop.run_until_complete(_try_lock(connection))):
                if time.monotonic() >= deadline:
                    pytest.fail(
                        f"Another test run still holds the test database lock (advisory lock key "
                        f"{TEST_DB_LOCK_KEY}) after {TEST_DB_LOCK_TIMEOUT_SECONDS:.0f} s. Let it finish, or "
                        f"stop the stale pytest process, then run the tests again.",
                        pytrace=False,
                    )
                if not announced:
                    _announce(pytestconfig, "waiting for another test run to release the test database")
                    announced = True
                time.sleep(TEST_DB_LOCK_POLL_SECONDS)
            yield
        finally:
            loop.run_until_complete(_close(connection, unlock=locked))
    finally:
        loop.close()


@pytest.fixture(scope="session", autouse=True)
def apply_migrations(test_db_lock: None) -> Iterator[None]:
    """Run real Alembic migrations against the test DB once per test session.

    This proves the migration files themselves are correct (not just the
    current model definitions), matching FR/Phase 1's "migration applies
    cleanly" requirement.

    It depends on test_db_lock so the lock is taken before the upgrade and
    released only after the downgrade, because pytest tears a fixture down
    before the fixtures it depends on.
    """
    settings = get_settings()
    config = _alembic_config(settings.test_database_url)
    command.upgrade(config, "head")
    yield
    command.downgrade(config, "base")


@pytest.fixture(autouse=True)
def fresh_rate_limits() -> None:
    """New, empty limiters with the default limits for every test. The
    limiters live on the app for the whole process, so without this one
    test's login attempts would count against the next test's."""
    app.state.rate_limits = RateLimits.from_settings(get_settings())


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
        session = AsyncSession(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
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
