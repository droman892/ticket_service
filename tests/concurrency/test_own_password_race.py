"""A self-service password change racing a reset, an admin change, a
deactivation or another self-service change.

The change is checked against the account as it stood when the request
began, and the two password hashes take long enough for another change to
commit in between. That other change must win. Otherwise someone who knows
the old password could take back an account its owner has just reset, or
keep using one an admin has just deactivated.
"""

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.config import get_settings
from src.core.security import hash_password, verify_password
from src.models import PasswordResetToken, User
from src.repositories import password_reset_token_repository
from src.schemas.user import UserUpdate
from src.services import password_reset_service, user_service
from src.services.password_reset_service import issue_reset_code, redeem_reset_code
from src.services.user_service import (
    CredentialsRevokedError,
    apply_password_hash,
    change_own_password,
    update_user,
)

from .conftest import overlap

# Long enough for an unblocked write to commit, which takes a few
# milliseconds against the local database.
_BLOCKED_FOR_SECONDS = 0.3


async def _stored(session_factory: async_sessionmaker[AsyncSession], user_id: int) -> User:
    async with session_factory() as session:
        stored = await session.get(User, user_id)
    assert stored is not None
    return stored


def _commit_during_hashing(monkeypatch: pytest.MonkeyPatch, change: Callable[[], Awaitable[None]]) -> None:
    """Makes `change` commit while change_own_password hashes the new
    password, after it has verified the old one and before it locks."""
    real_hash = user_service.hash_password_async

    async def hash_while_another_change_commits(password: str) -> str:
        await change()
        return await real_hash(password)

    monkeypatch.setattr(user_service, "hash_password_async", hash_while_another_change_commits)


async def test_a_reset_that_commits_while_the_new_password_is_hashed_is_not_overwritten(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_committed_user(username="agent1", password="old-password")

    async def reset() -> None:
        async with session_factory() as other:
            target = await other.get(User, user.id)
            assert target is not None
            apply_password_hash(target, hash_password("reset-password"))
            await other.commit()

    _commit_during_hashing(monkeypatch, reset)

    async with session_factory() as session:
        # Loaded at the start of the request, as get_current_user does.
        requester = await session.get(User, user.id)
        assert requester is not None
        with pytest.raises(CredentialsRevokedError):
            await change_own_password(session, requester, "old-password", "attacker-password")

    assert verify_password("reset-password", (await _stored(session_factory, user.id)).password_hash)


async def test_the_current_password_after_a_reset_mid_request_is_not_called_incorrect(
    session_factory: async_sessionmaker[AsyncSession], make_committed_user: Callable[..., Awaitable[User]]
) -> None:
    user = await make_committed_user(username="agent1", password="old-password")

    async with session_factory() as session:
        requester = await session.get(User, user.id)
        assert requester is not None
        # The reset commits after the request authenticated and before the
        # current password is checked.
        async with session_factory() as other:
            target = await other.get(User, user.id)
            assert target is not None
            apply_password_hash(target, hash_password("reset-password"))
            await other.commit()

        with pytest.raises(CredentialsRevokedError):
            await change_own_password(session, requester, "reset-password", "new-password")

    assert verify_password("reset-password", (await _stored(session_factory, user.id)).password_hash)


async def test_a_deactivation_that_commits_while_the_new_password_is_hashed_refuses_the_change(
    live_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_committed_user(username="agent1", password="old-password")
    login = await live_client.post("/auth/login", json={"username": "agent1", "password": "old-password"})
    token = login.json()["access_token"]

    async def deactivate() -> None:
        async with session_factory() as other:
            target = await other.get(User, user.id)
            assert target is not None
            target.is_active = False
            await other.commit()

    _commit_during_hashing(monkeypatch, deactivate)

    response = await live_client.post(
        "/auth/change-password",
        json={"current_password": "old-password", "new_password": "new-password"},
        headers={"Authorization": f"Bearer {token}"},
    )

    # The token stopped being accepted mid-request, so the answer is the one
    # get_current_user would now give it.
    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert verify_password("old-password", (await _stored(session_factory, user.id)).password_hash)


async def test_the_reset_password_sent_mid_request_gets_401_not_incorrect(
    live_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_committed_user(username="agent1", password="old-password")
    login = await live_client.post("/auth/login", json={"username": "agent1", "password": "old-password"})
    token = login.json()["access_token"]
    reset_hash = hash_password("reset-password")
    real_verify = user_service.verify_password_async

    async def verify_after_a_reset_commits(password: str, password_hash: str) -> bool:
        # The request has authenticated, and the reset lands before the
        # current password is checked.
        async with session_factory() as other:
            target = await other.get(User, user.id)
            assert target is not None
            apply_password_hash(target, reset_hash)
            await other.commit()
        return await real_verify(password, password_hash)

    monkeypatch.setattr(user_service, "verify_password_async", verify_after_a_reset_commits)

    response = await live_client.post(
        "/auth/change-password",
        json={"current_password": "reset-password", "new_password": "new-password"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Not authenticated"}
    assert verify_password("reset-password", (await _stored(session_factory, user.id)).password_hash)


async def test_two_changes_by_the_same_user_at_once_let_only_one_through(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_committed_user(username="agent1", password="old-password")
    # Both changes finish hashing before either takes the row lock.
    monkeypatch.setattr(user_service, "hash_password_async", overlap(user_service.hash_password_async, after=True))

    async def change(new_password: str) -> None:
        async with session_factory() as session:
            requester = await session.get(User, user.id)
            assert requester is not None
            await change_own_password(session, requester, "old-password", new_password)

    results = await asyncio.gather(change("first-password"), change("second-password"), return_exceptions=True)

    assert sorted(type(result).__name__ for result in results) == ["CredentialsRevokedError", "NoneType"]
    winner = "first-password" if results[0] is None else "second-password"
    stored = await _stored(session_factory, user.id)
    assert verify_password(winner, stored.password_hash)
    assert stored.token_version == user.token_version + 1


async def _run_while_the_change_holds_its_lock(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    user: User,
    competitor: Callable[[AsyncSession, User], Awaitable[None]],
) -> User:
    """Starts `competitor` once change_own_password holds its row lock and
    has applied the new hash, checks that it cannot commit until the change
    does, and returns the user as stored once both have finished."""

    async def run_competitor() -> None:
        async with session_factory() as other:
            target = await other.get(User, user.id)
            assert target is not None
            await competitor(other, target)

    started: list[asyncio.Task[None]] = []
    real_apply = user_service.apply_password_hash

    def apply_then_start_the_competitor(target: User, password_hash: str) -> None:
        real_apply(target, password_hash)
        # Only the change under test starts one. The competitor may apply a
        # hash through this same function.
        if not started:
            started.append(asyncio.ensure_future(run_competitor()))

    real_commit = AsyncSession.commit

    async def commit_once_the_competitor_is_blocked(self: AsyncSession) -> None:
        if started and self is change_session:
            done, _ = await asyncio.wait(started, timeout=_BLOCKED_FOR_SECONDS)
            # Without the row lock the competitor would commit here, and the
            # change's write would then overwrite it.
            assert not done
        await real_commit(self)

    monkeypatch.setattr(user_service, "apply_password_hash", apply_then_start_the_competitor)
    monkeypatch.setattr(AsyncSession, "commit", commit_once_the_competitor_is_blocked)

    try:
        async with session_factory() as change_session:
            requester = await change_session.get(User, user.id)
            assert requester is not None
            await change_own_password(change_session, requester, "old-password", "own-password")
    finally:
        # Awaited even when the change failed, so a failing run reports its
        # own assertion and leaves no session open for the teardown.
        if started:
            await started[0]
    return await _stored(session_factory, user.id)


async def test_a_reset_that_arrives_after_the_lock_waits_for_the_change_and_then_wins(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_committed_user(username="agent1", password="old-password")
    # Hashed up front, because the synchronous hash would block the event
    # loop for most of the window in which the competitor must be seen
    # waiting.
    reset_hash = hash_password("reset-password")

    async def reset(session: AsyncSession, target: User) -> None:
        apply_password_hash(target, reset_hash)
        await session.commit()

    stored = await _run_while_the_change_holds_its_lock(session_factory, monkeypatch, user, reset)

    assert verify_password("reset-password", stored.password_hash)
    assert stored.token_version == user.token_version + 2


async def test_a_real_reset_confirm_that_arrives_after_the_lock_waits_and_then_wins(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A self-service change does not cancel the owner's emailed code.
    # Otherwise whoever knows the old password could keep changing it and
    # stop the owner from ever completing a reset.
    user = await make_committed_user(username="agent1", password="old-password")
    async with session_factory() as session:
        issued = await issue_reset_code(session, user.email, get_settings())
    assert issued is not None
    # Hashed up front, as in the reset test above, so the confirm reaches
    # the user row lock inside the window in which it must be seen waiting.
    reset_hash = hash_password("reset-password")

    async def precomputed_hash(_password: str) -> str:
        return reset_hash

    monkeypatch.setattr(password_reset_service, "hash_password_async", precomputed_hash)
    # The confirm's own UPDATE would also wait for the change, so the
    # outcome alone cannot show that the confirm waits at its user row
    # lock. Recording whether the change had committed when the confirm
    # went on to its codes can.
    real_lock_codes = password_reset_token_repository.lock_unused_for_user
    change_committed_before_codes: list[bool] = []

    async def lock_codes_after_recording(session: AsyncSession, user_id: int) -> list[PasswordResetToken]:
        # Read on the confirm's own connection, because opening another
        # one can take longer than the window. Each statement sees the
        # latest committed state under READ COMMITTED.
        version = await session.scalar(select(User.token_version).where(User.id == user_id))
        change_committed_before_codes.append(version == user.token_version + 1)
        return await real_lock_codes(session, user_id)

    monkeypatch.setattr(password_reset_token_repository, "lock_unused_for_user", lock_codes_after_recording)

    async def confirm(session: AsyncSession, _target: User) -> None:
        await redeem_reset_code(session, issued.code, "reset-password")

    stored = await _run_while_the_change_holds_its_lock(session_factory, monkeypatch, user, confirm)

    assert change_committed_before_codes == [True]
    assert verify_password("reset-password", stored.password_hash)
    assert stored.token_version == user.token_version + 2


async def test_an_admin_change_that_arrives_after_the_lock_waits_for_the_change_and_then_wins(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_committed_user(username="agent1", password="old-password")

    async def admin_change(session: AsyncSession, target: User) -> None:
        await update_user(session, target, UserUpdate(password="admin-password"))

    stored = await _run_while_the_change_holds_its_lock(session_factory, monkeypatch, user, admin_change)

    assert verify_password("admin-password", stored.password_hash)
    assert stored.token_version == user.token_version + 2


async def test_a_deactivation_that_arrives_after_the_lock_waits_and_then_applies(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_committed_user(username="agent1", password="old-password")

    async def deactivate(session: AsyncSession, target: User) -> None:
        await update_user(session, target, UserUpdate(is_active=False))

    stored = await _run_while_the_change_holds_its_lock(session_factory, monkeypatch, user, deactivate)

    assert stored.is_active is False
    assert verify_password("own-password", stored.password_hash)
    assert stored.token_version == user.token_version + 1


async def test_a_change_with_no_concurrent_change_still_succeeds(
    session_factory: async_sessionmaker[AsyncSession], make_committed_user: Callable[..., Awaitable[User]]
) -> None:
    user = await make_committed_user(username="agent1", password="old-password")

    async with session_factory() as session:
        requester = await session.get(User, user.id)
        assert requester is not None
        await change_own_password(session, requester, "old-password", "new-password")

    stored = await _stored(session_factory, user.id)
    assert verify_password("new-password", stored.password_hash)
    assert stored.token_version == user.token_version + 1
