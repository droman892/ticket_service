"""Reset requests racing an admin change or another reset request.

A code is only safe while it can reach nobody but the account's owner. An
admin email change, password change or deactivation must therefore cancel
every code, including one a request is issuing at that moment, and only one
code per account may work at a time (FR24), even when two requests arrive
together.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.config import get_settings
from src.models import PasswordResetToken, Role, User
from src.repositories import password_reset_token_repository, user_repository
from src.schemas.user import UserUpdate
from src.services import password_reset_service
from src.services.password_reset_service import issue_reset_code
from src.services.user_service import LastAdminError, update_user

from .conftest import overlap

# Long enough for an unblocked write to commit, which takes a few
# milliseconds against the local database.
_BLOCKED_FOR_SECONDS = 0.3


async def _unused_codes(session_factory: async_sessionmaker[AsyncSession], user_id: int) -> int:
    async with session_factory() as session:
        result = await session.execute(
            select(func.count())
            .select_from(PasswordResetToken)
            .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
        )
        return result.scalar_one()


async def _change_email(session_factory: async_sessionmaker[AsyncSession], user_id: int, email: str) -> None:
    async with session_factory() as session:
        target = await session.get(User, user_id)
        assert target is not None
        await update_user(session, target, UserUpdate(email=email))


async def test_a_request_that_read_the_old_address_issues_no_code_after_the_email_changes(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The request found the account by its old address, then an admin
    # replaced that address before the code was stored. A code issued now
    # would go to the inbox the admin just took away.
    agent = await make_committed_user(username="agent1")
    real_get_by_email = user_repository.get_by_email

    async def read_then_admin_changes_email(session: AsyncSession, email: str) -> User | None:
        found = await real_get_by_email(session, email)
        await _change_email(session_factory, agent.id, "new@example.com")
        return found

    monkeypatch.setattr(password_reset_service.user_repository, "get_by_email", read_then_admin_changes_email)

    async with session_factory() as session:
        issued = await issue_reset_code(session, "agent1@example.com", get_settings())

    assert issued is None
    assert await _unused_codes(session_factory, agent.id) == 0


async def test_a_code_issued_while_an_email_change_waits_is_cancelled_by_that_change(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The request already holds its locks and is about to store a code for
    # the old address when the email change arrives. The change waits for
    # it and then cancels that code, so the email to the old address is
    # useless and no code is left working.
    agent = await make_committed_user(username="agent1")
    async with session_factory() as session:
        assert await issue_reset_code(session, agent.email, get_settings()) is not None

    real_lock = password_reset_token_repository.lock_unused_for_user
    codes_locked = asyncio.Event()
    calls = 0

    async def lock_then_pause(session: AsyncSession, user_id: int) -> list[PasswordResetToken]:
        nonlocal calls
        calls += 1
        locked = await real_lock(session, user_id)
        if calls == 1:
            codes_locked.set()
            await asyncio.sleep(_BLOCKED_FOR_SECONDS)
        return locked

    monkeypatch.setattr(password_reset_token_repository, "lock_unused_for_user", lock_then_pause)

    async def request() -> Any:
        async with session_factory() as session:
            return await issue_reset_code(session, agent.email, get_settings())

    async def change_email_once_codes_are_locked() -> None:
        await codes_locked.wait()
        await _change_email(session_factory, agent.id, "new@example.com")

    issued, _ = await asyncio.gather(request(), change_email_once_codes_are_locked())

    assert issued is not None and issued.email == "agent1@example.com"
    assert await _unused_codes(session_factory, agent.id) == 0


async def test_patching_an_unchanged_email_does_not_wait_for_key_share_holders(
    session_factory: async_sessionmaker[AsyncSession], make_committed_user: Callable[..., Awaitable[User]]
) -> None:
    # Only a real email change is a key update that needs FOR UPDATE. Taking
    # it for an unchanged address would make the PATCH wait for every
    # insert that references the user, such as a ticket decision.
    agent = await make_committed_user(username="agent1")

    async with session_factory() as holder:
        await user_repository.get_by_id_for_key_share(holder, agent.id)
        patch = asyncio.ensure_future(_change_email(session_factory, agent.id, agent.email))
        try:
            done, _ = await asyncio.wait({patch}, timeout=2.0)
            assert done
        finally:
            await holder.commit()
            await patch


async def test_two_reset_requests_at_once_leave_one_working_code(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # FR24: each new code cancels the earlier ones. Two requests that both
    # found no earlier code would otherwise both store one.
    agent = await make_committed_user(username="agent1")
    monkeypatch.setattr(
        password_reset_service.user_repository, "get_by_email", overlap(user_repository.get_by_email, after=True)
    )

    async def request() -> Any:
        async with session_factory() as session:
            return await issue_reset_code(session, agent.email, get_settings())

    first, second = await asyncio.gather(request(), request())

    assert first is not None and second is not None
    assert await _unused_codes(session_factory, agent.id) == 1


async def _request_while_an_admin_change_is_uncommitted(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    user: User,
    data: UserUpdate,
) -> tuple[bool, Any]:
    """Holds update_user open just after it has cancelled the account's
    codes, sends a reset request meanwhile, and then lets the change commit.
    Returns whether the request finished while the change was still open,
    and what the request returned."""
    real_cancel = password_reset_token_repository.cancel_unused
    cancelled = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def cancel_then_hold(session: AsyncSession, user_id: int, used_at: Any) -> None:
        nonlocal calls
        calls += 1
        await real_cancel(session, user_id, used_at)
        if calls == 1:
            cancelled.set()
            await release.wait()

    monkeypatch.setattr(password_reset_token_repository, "cancel_unused", cancel_then_hold)

    async with session_factory() as admin_session, session_factory() as request_session:
        # Both connections are opened up front, because opening one can take
        # longer than the window in which the request must be seen waiting.
        target = await admin_session.get(User, user.id)
        assert target is not None
        await request_session.execute(select(1))
        await request_session.commit()

        change = asyncio.ensure_future(update_user(admin_session, target, data))
        try:
            await cancelled.wait()
            request = asyncio.ensure_future(issue_reset_code(request_session, user.email, get_settings()))
            done, _ = await asyncio.wait({request}, timeout=_BLOCKED_FOR_SECONDS)
        finally:
            release.set()
            await change
        return bool(done), await request


async def test_a_reset_request_during_a_deactivation_issues_no_code(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The request's KEY SHARE lock does not wait for a deactivation. Without
    # another lock it would see the account still active and store a code
    # the deactivation never saw, which would work after a reactivation.
    agent = await make_committed_user(username="agent1")

    finished_early, issued = await _request_while_an_admin_change_is_uncommitted(
        session_factory, monkeypatch, agent, UserUpdate(is_active=False)
    )

    assert not finished_early
    assert issued is None
    assert await _unused_codes(session_factory, agent.id) == 0


async def test_a_reset_request_during_an_admin_password_change_waits_for_it(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A code stored while the change is open would be committed before the
    # change and still work after it. Waiting means the only code that
    # works is one issued after the change.
    agent = await make_committed_user(username="agent1")

    finished_early, issued = await _request_while_an_admin_change_is_uncommitted(
        session_factory, monkeypatch, agent, UserUpdate(password="admin-set-password")
    )

    assert not finished_early
    assert issued is not None
    assert await _unused_codes(session_factory, agent.id) == 1


async def test_a_refused_last_admin_deactivation_leaves_a_sent_code_working(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
) -> None:
    # The codes are cancelled before the admin check, so a refused update
    # must roll that back, even if its caller goes on to commit the session.
    admin = await make_committed_user(username="admin1", role=Role.ADMIN)
    async with session_factory() as session:
        assert await issue_reset_code(session, admin.email, get_settings()) is not None

    async with session_factory() as session:
        target = await session.get(User, admin.id)
        assert target is not None
        with pytest.raises(LastAdminError):
            await update_user(session, target, UserUpdate(is_active=False))
        await session.commit()

    assert await _unused_codes(session_factory, admin.id) == 1
