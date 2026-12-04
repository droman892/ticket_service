"""Which locks a role or activation change takes, and what they block.

Only a change that removes an active admin needs to know how many admins
are left. Every other change must lock nothing beyond its own target row,
so an agent edit never waits behind an unrelated admin row, and a ticket
decision by an admin is never blocked by another admin's removal.

Every session that could block sets a 1 second lock_timeout, so a
regression fails fast with a lock timeout instead of hanging the suite.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import BigInteger, func, literal, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.api.deps import get_email_sender
from src.config import get_settings
from src.core.security import create_access_token
from src.db import get_session
from src.main import app
from src.models import Role, Status, Ticket, TicketResolution, User
from src.models.ticket_resolution import ResolutionDecision
from src.repositories import user_repository
from src.repositories.user_repository import ADMIN_REMOVAL_LOCK_KEY
from src.schemas.user import UserUpdate
from src.services.user_service import LastAdminError, update_user

_LOCK_TIMEOUT = text("SET LOCAL lock_timeout = '1s'")


def _headers(user: User) -> dict[str, str]:
    token = create_access_token(
        user_id=user.id, role=user.role.value, token_version=user.token_version, settings=get_settings()
    )
    return {"Authorization": f"Bearer {token}"}


async def _active_admins(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(User).where(User.role == Role.ADMIN, User.is_active.is_(True))
        )
    assert count is not None
    return count


async def _wait_until_blocked_on_a_lock(session_factory: async_sessionmaker[AsyncSession], pid: int) -> None:
    """Return once backend `pid` is waiting for a lock. Polls well inside
    the 1 second lock_timeout, so the waiter is still waiting afterwards."""
    async with session_factory() as observer:
        for _ in range(50):
            wait = await observer.scalar(
                text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
            )
            if wait == "Lock":
                return
            await observer.rollback()
            await asyncio.sleep(0.01)
    pytest.fail(f"backend {pid} never waited for a lock")


@pytest_asyncio.fixture
async def client_with_lock_timeout(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncClient]:
    """Like live_client, but each request's transaction gives up on any
    lock it waits more than 1 second for."""

    async def override_get_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            await session.execute(_LOCK_TIMEOUT)
            yield session

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_email_sender] = lambda: lambda to, subject, body: None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_email_sender, None)


@pytest.mark.parametrize(
    "change", [UserUpdate(is_active=False), UserUpdate(role=Role.AGENT)], ids=["deactivate", "role_agent"]
)
async def test_deactivating_an_agent_does_not_wait_for_a_locked_admin_row(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    change: UserUpdate,
) -> None:
    # The agent is not an admin, so the change cannot remove admin access
    # and has no reason to look at, let alone lock, any admin's row.
    admin = await make_committed_user(username="admin1", role=Role.ADMIN)
    agent = await make_committed_user(username="agent1")

    async with session_factory() as holder:
        await holder.execute(select(User.id).where(User.id == admin.id).with_for_update())

        async with session_factory() as request_session:
            await request_session.execute(_LOCK_TIMEOUT)
            target = await request_session.get(User, agent.id)
            assert target is not None
            updated = await update_user(request_session, target, change)

        await holder.rollback()

    assert updated.role is Role.AGENT
    assert updated.is_active is (change.is_active is not False)


async def test_deactivating_an_agent_does_not_wait_for_the_admin_removal_lock(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
) -> None:
    # A slow admin removal elsewhere must not hold up agent edits.
    await make_committed_user(username="admin1", role=Role.ADMIN)
    agent = await make_committed_user(username="agent1")

    async with session_factory() as holder:
        await holder.execute(select(func.pg_advisory_xact_lock(literal(ADMIN_REMOVAL_LOCK_KEY, BigInteger))))

        async with session_factory() as request_session:
            await request_session.execute(_LOCK_TIMEOUT)
            target = await request_session.get(User, agent.id)
            assert target is not None
            updated = await update_user(request_session, target, UserUpdate(is_active=False))

        await holder.rollback()

    assert updated.is_active is False


async def test_a_promotion_committed_while_a_deactivation_waits_is_seen(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
) -> None:
    # The request read B as an agent. Before it can lock B, another
    # transaction makes B the only active admin and commits while the
    # request is waiting for B's row. Deciding on anything but the version
    # committed after that wait would treat this as an agent edit and
    # leave no active admin.
    admin_a = await make_committed_user(username="admin_a", role=Role.ADMIN)
    agent_b = await make_committed_user(username="agent_b")

    async with session_factory() as request_session:
        await request_session.execute(_LOCK_TIMEOUT)
        pid = await request_session.scalar(text("SELECT pg_backend_pid()"))
        assert pid is not None
        stale_b = await request_session.get(User, agent_b.id)
        assert stale_b is not None and stale_b.role is Role.AGENT

        async with session_factory() as other:
            await other.execute(update(User).where(User.id == agent_b.id).values(role=Role.ADMIN))
            await other.execute(update(User).where(User.id == admin_a.id).values(is_active=False))

            deactivation = asyncio.create_task(update_user(request_session, stale_b, UserUpdate(is_active=False)))
            try:
                await _wait_until_blocked_on_a_lock(session_factory, pid)
                assert not deactivation.done()
                await other.commit()
            finally:
                # Releases the row locks if the test failed before the
                # commit, so the task can finish before its session closes.
                await other.rollback()
                await asyncio.wait([deactivation])

        with pytest.raises(LastAdminError):
            deactivation.result()

    assert await _active_admins(session_factory) == 1


@pytest.mark.parametrize(
    ("admin_count", "expected_statuses"), [(3, [200, 200]), (2, [200, 409])], ids=["three_admins", "two_admins"]
)
async def test_two_admin_removals_that_each_hold_their_target_do_not_deadlock(
    client_with_lock_timeout: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
    admin_count: int,
    expected_statuses: list[int],
) -> None:
    # Both requests lock their own target row, then both ask for the
    # removal lock. The one that gets it must be able to finish without
    # waiting on the other's row, and the other must then count admins
    # again from what has committed since.
    admins = [await make_committed_user(username=f"admin{n}", role=Role.ADMIN) for n in range(admin_count)]
    first, second = admins[0], admins[1]
    caller = admins[2] if admin_count == 3 else None
    both_hold_their_target = asyncio.Barrier(2)
    real_lock = user_repository.lock_admin_removals

    async def lock_once_both_hold_their_target(session: AsyncSession) -> None:
        # Fails the request (and the test) if the other never gets here.
        await asyncio.wait_for(both_hold_their_target.wait(), timeout=5)
        await real_lock(session)

    monkeypatch.setattr(user_repository, "lock_admin_removals", lock_once_both_hold_their_target)

    responses = await asyncio.gather(
        client_with_lock_timeout.patch(
            f"/users/{first.id}", json={"is_active": False}, headers=_headers(caller or second)
        ),
        client_with_lock_timeout.patch(
            f"/users/{second.id}", json={"is_active": False}, headers=_headers(caller or first)
        ),
    )

    assert sorted(response.status_code for response in responses) == expected_statuses
    assert await _active_admins(session_factory) == 1


async def test_an_admin_removal_does_not_block_a_ticket_decision_recorded_by_an_admin(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Inserting a resolution takes a key-share lock on the user it names.
    # A removal that locked admin rows FOR UPDATE would block every ticket
    # decision by those admins until it committed.
    leaving = await make_committed_user(username="admin1", role=Role.ADMIN)
    staying = await make_committed_user(username="admin2", role=Role.ADMIN)
    async with session_factory() as setup:
        ticket = Ticket(ticket_id="123456789", customer="Acme", priority="low", status=Status.RESOLVED, hours=1)
        setup.add(ticket)
        await setup.commit()

    holding_both_locks = asyncio.Event()
    release = asyncio.Event()
    real_lock = user_repository.lock_admin_removals

    async def lock_then_pause(session: AsyncSession) -> None:
        await real_lock(session)
        holding_both_locks.set()
        await asyncio.wait_for(release.wait(), timeout=5)

    monkeypatch.setattr(user_repository, "lock_admin_removals", lock_then_pause)

    async with session_factory() as request_session:
        target = await request_session.get(User, leaving.id)
        assert target is not None
        removal = asyncio.create_task(update_user(request_session, target, UserUpdate(is_active=False)))
        try:
            await asyncio.wait_for(holding_both_locks.wait(), timeout=5)

            async with session_factory() as decision:
                await decision.execute(_LOCK_TIMEOUT)
                for admin in (leaving, staying):
                    decision.add(
                        TicketResolution(
                            ticket_id=ticket.id, decision=ResolutionDecision.ACCEPTED, decided_by_id=admin.id
                        )
                    )
                await decision.commit()
        finally:
            # Let the removal finish before its session closes, even when
            # the insert failed, or the close races the running task.
            release.set()
            await asyncio.wait([removal])
        updated = removal.result()

    assert updated.is_active is False
    async with session_factory() as check:
        recorded = await check.scalar(select(func.count()).select_from(TicketResolution))
    assert recorded == 2


async def test_a_removal_that_also_changes_the_email_waits_for_a_ticket_decision_before_taking_the_removal_lock(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
) -> None:
    # Changing email, a unique-indexed column, takes FOR UPDATE on the row,
    # which conflicts with the key-share lock an open ticket decision holds
    # on the user it names. If the removal first locked its target in the
    # weaker NO KEY UPDATE mode, it would take the removal lock and only
    # then wait for that decision in its UPDATE. The holder of the removal
    # lock must not wait on any row lock, so the wait has to come before it, and
    # another removal must be able to take the lock meanwhile.
    await make_committed_user(username="admin_a", role=Role.ADMIN)
    leaving = await make_committed_user(username="admin_b", role=Role.ADMIN)

    async with session_factory() as decision:
        await decision.execute(select(User.id).where(User.id == leaving.id).with_for_update(read=True, key_share=True))

        async with session_factory() as request_session:
            await request_session.execute(_LOCK_TIMEOUT)
            pid = await request_session.scalar(text("SELECT pg_backend_pid()"))
            assert pid is not None
            target = await request_session.get(User, leaving.id)
            assert target is not None
            change = UserUpdate(role=Role.AGENT, email="admin_b.new@example.com")
            removal = asyncio.create_task(update_user(request_session, target, change))
            try:
                await _wait_until_blocked_on_a_lock(session_factory, pid)
                async with session_factory() as other_removal:
                    other_got_the_lock = await other_removal.scalar(
                        select(func.pg_try_advisory_xact_lock(literal(ADMIN_REMOVAL_LOCK_KEY, BigInteger)))
                    )
                    await other_removal.rollback()
                assert other_got_the_lock is True
            finally:
                await decision.rollback()
                await asyncio.wait([removal])
            updated = removal.result()

    assert updated.role is Role.AGENT
    assert updated.email == "admin_b.new@example.com"
