"""The first-admin command (src/cli.py).

main() runs its own event loop, as it does from a terminal, so these tests
are synchronous and use committed rows. NullPool opens a fresh connection
for each use, so the engine works in whichever loop main() creates. Every
table is emptied afterwards, as in tests/concurrency/.
"""

import asyncio
from collections.abc import Iterator

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.cli import PASSWORD_ENV, main
from src.config import get_settings
from src.core.security import verify_password
from src.models import Role, User

_EMPTY = text("TRUNCATE ticket_resolutions, password_reset_tokens, tickets, users RESTART IDENTITY CASCADE")


@pytest.fixture
def factory() -> Iterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(get_settings().test_database_url, poolclass=NullPool)

    async def empty() -> None:
        async with engine.begin() as connection:
            await connection.execute(_EMPTY)

    asyncio.run(empty())
    yield async_sessionmaker(engine, expire_on_commit=False)
    asyncio.run(empty())


def _users(factory: async_sessionmaker[AsyncSession]) -> list[User]:
    async def load() -> list[User]:
        async with factory() as session:
            return list((await session.execute(select(User))).scalars())

    return asyncio.run(load())


def test_create_admin_prompts_twice_and_creates_an_active_admin(
    factory: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(PASSWORD_ENV, raising=False)
    replies = ["a-strong-password", "a-strong-password"]

    code = main(
        ["create-admin", "--username", "root", "--email", "Root@Example.com"],
        session_factory=factory,
        prompt=lambda _: replies.pop(0),
    )

    assert code == 0
    assert capsys.readouterr().out == "Created admin root (id 1).\n"
    [user] = _users(factory)
    assert (user.username, user.email, user.role, user.is_active) == ("root", "root@example.com", Role.ADMIN, True)
    assert verify_password("a-strong-password", user.password_hash)


def test_the_password_can_come_from_the_environment_for_unattended_setup(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PASSWORD_ENV, "from-the-environment")

    def no_prompt(_: str) -> str:
        raise AssertionError("must not prompt when the variable is set")

    code = main(
        ["create-admin", "--username", "root", "--email", "r@example.com"], session_factory=factory, prompt=no_prompt
    )

    assert code == 0
    assert verify_password("from-the-environment", _users(factory)[0].password_hash)


def test_mismatched_passwords_create_nothing(
    factory: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(PASSWORD_ENV, raising=False)
    replies = ["first-password", "second-password"]

    code = main(
        ["create-admin", "--username", "root", "--email", "r@example.com"],
        session_factory=factory,
        prompt=lambda _: replies.pop(0),
    )

    assert code == 1
    assert capsys.readouterr().err == "The passwords do not match. Nothing was created.\n"
    assert _users(factory) == []


def test_a_short_password_is_refused_without_echoing_it(
    factory: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PASSWORD_ENV, "short7!")

    code = main(["create-admin", "--username", "root", "--email", "r@example.com"], session_factory=factory)

    assert code == 1
    error = capsys.readouterr().err
    assert error.startswith("Invalid input. password: ")
    assert "short7!" not in error
    assert _users(factory) == []


def test_a_taken_username_is_reported_and_nothing_changes(
    factory: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PASSWORD_ENV, "a-strong-password")
    args = ["create-admin", "--username", "root", "--email", "r@example.com"]
    assert main(args, session_factory=factory) == 0
    capsys.readouterr()

    code = main(["create-admin", "--username", "root", "--email", "other@example.com"], session_factory=factory)

    assert code == 1
    assert capsys.readouterr().err == "username is already in use. Nothing was created.\n"
    assert len(_users(factory)) == 1


def test_a_taken_email_is_reported_whatever_its_case_and_nothing_changes(
    factory: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PASSWORD_ENV, "a-strong-password")
    assert main(["create-admin", "--username", "root", "--email", "r@example.com"], session_factory=factory) == 0
    capsys.readouterr()

    code = main(["create-admin", "--username", "second", "--email", "R@Example.com"], session_factory=factory)

    assert code == 1
    assert capsys.readouterr().err == "email is already in use. Nothing was created.\n"
    assert [user.username for user in _users(factory)] == ["root"]


def test_an_invalid_email_is_refused_with_the_field_named_and_nothing_created(
    factory: async_sessionmaker[AsyncSession], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PASSWORD_ENV, "a-strong-password")

    code = main(["create-admin", "--username", "root", "--email", "not-an-address"], session_factory=factory)

    assert code == 1
    assert capsys.readouterr().err == "Invalid input. email: Value error, must be a valid email address\n"
    assert _users(factory) == []


def test_the_engine_is_disposed_so_no_connection_outlives_the_event_loop(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    # main() runs its own event loop and closes it on return. A pooled
    # connection left behind belongs to that closed loop, and closing it
    # later fails. The `factory` fixture still empties the tables.
    monkeypatch.setenv(PASSWORD_ENV, "a-strong-password")
    engine = create_async_engine(get_settings().test_database_url)
    pooled = async_sessionmaker(engine, expire_on_commit=False)

    code = main(["create-admin", "--username", "root", "--email", "r@example.com"], session_factory=pooled)

    assert code == 0
    assert engine.sync_engine.pool.checkedin() == 0
