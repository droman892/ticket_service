"""An agent deactivated while a ticket is being assigned to them.

Assigning a ticket checks that the agent is active. Without a lock on the
agent's row, a deactivation that commits between that check and the
ticket's commit leaves a new ticket with an agent who can no longer log in.

Every session that could block sets a 1 second lock_timeout, so a
regression fails fast with a lock timeout instead of hanging the suite.
"""

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.models import Priority, Status, Ticket, User
from src.schemas.ticket import TicketCreate, TicketUpdate
from src.schemas.user import UserUpdate
from src.services import ticket_service
from src.services.ticket_service import InvalidAssignedAgentError, create_ticket, update_ticket
from src.services.user_service import update_user

_LOCK_TIMEOUT = text("SET LOCAL lock_timeout = '1s'")


async def _backend_pid(session: AsyncSession) -> int:
    pid = await session.scalar(text("SELECT pg_backend_pid()"))
    assert pid is not None
    return pid


async def _wait_until_blocked_or_done(
    session_factory: async_sessionmaker[AsyncSession], pid: int, task: asyncio.Task[object]
) -> None:
    """Return once `task` has finished or backend `pid` is waiting for a
    lock. Polls well inside the 1 second lock_timeout."""
    async with session_factory() as observer:
        for _ in range(50):
            if task.done():
                return
            wait = await observer.scalar(
                text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}
            )
            if wait == "Lock":
                return
            await observer.rollback()
            await asyncio.sleep(0.01)
    pytest.fail(f"backend {pid} neither finished nor waited for a lock")


async def _make_new_ticket(session_factory: async_sessionmaker[AsyncSession]) -> Ticket:
    async with session_factory() as session:
        ticket = Ticket(ticket_id="111111111", customer="Acme", priority="low", status=Status.NEW, hours=1)
        session.add(ticket)
        await session.commit()
        return ticket


async def _assign_on_create(session: AsyncSession, agent_id: int, existing: Ticket | None) -> Ticket:
    data = TicketCreate(
        ticket_id="123456789", customer="Acme", priority=Priority.LOW, hours=Decimal(1), assigned_agent_id=agent_id
    )
    return await create_ticket(session, data)


async def _assign_on_update(session: AsyncSession, agent_id: int, existing: Ticket | None) -> Ticket:
    assert existing is not None
    ticket = await session.get(Ticket, existing.id)
    assert ticket is not None
    return await update_ticket(session, ticket, TicketUpdate(assigned_agent_id=agent_id))


_ASSIGNMENTS = pytest.mark.parametrize("assign", [_assign_on_create, _assign_on_update], ids=["create", "update"])


async def _tickets_assigned_to(session_factory: async_sessionmaker[AsyncSession], agent: User) -> int:
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(Ticket).where(Ticket.assigned_agent_id == agent.id)
        )
    assert count is not None
    return count


@_ASSIGNMENTS
async def test_an_assignment_made_while_the_agent_is_being_deactivated_is_refused_once_that_commits(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    assign: Callable[[AsyncSession, int, Ticket | None], Awaitable[Ticket]],
) -> None:
    agent = await make_committed_user(username="agent1")
    existing = await _make_new_ticket(session_factory)

    async with session_factory() as deactivation:
        await deactivation.execute(update(User).where(User.id == agent.id).values(is_active=False))

        async with session_factory() as request_session:
            await request_session.execute(_LOCK_TIMEOUT)
            pid = await _backend_pid(request_session)
            assignment = asyncio.create_task(assign(request_session, agent.id, existing))
            try:
                await _wait_until_blocked_or_done(session_factory, pid, assignment)
                await deactivation.commit()
            finally:
                # Releases the agent's row if the test failed before the
                # commit, so the task can finish before its session closes.
                await deactivation.rollback()
                await asyncio.wait([assignment])

            with pytest.raises(InvalidAssignedAgentError):
                assignment.result()

    assert await _tickets_assigned_to(session_factory, agent) == 0


@_ASSIGNMENTS
async def test_a_deactivation_started_during_an_assignment_waits_and_leaves_the_ticket_assigned(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
    assign: Callable[[AsyncSession, int, Ticket | None], Awaitable[Ticket]],
) -> None:
    # The opposite order. The assignment checked the agent first, so it
    # stands, and the deactivation goes ahead after it. The ticket then
    # stays with the inactive agent until an admin reassigns it (FR21).
    agent = await make_committed_user(username="agent1")
    existing = await _make_new_ticket(session_factory)
    validated = asyncio.Event()
    release = asyncio.Event()
    real_validate = ticket_service._validate_assigned_agent

    async def validate_then_pause(session: AsyncSession, agent_id: int) -> None:
        await real_validate(session, agent_id)
        validated.set()
        await asyncio.wait_for(release.wait(), timeout=5)

    monkeypatch.setattr(ticket_service, "_validate_assigned_agent", validate_then_pause)

    async with session_factory() as request_session, session_factory() as deactivation_session:
        assignment = asyncio.create_task(assign(request_session, agent.id, existing))
        deactivation: asyncio.Task[User] | None = None
        try:
            await asyncio.wait_for(validated.wait(), timeout=5)
            await deactivation_session.execute(_LOCK_TIMEOUT)
            pid = await _backend_pid(deactivation_session)
            target = await deactivation_session.get(User, agent.id)
            assert target is not None
            deactivation = asyncio.create_task(update_user(deactivation_session, target, UserUpdate(is_active=False)))
            await _wait_until_blocked_or_done(session_factory, pid, deactivation)
            assert not deactivation.done()
        finally:
            release.set()
            await asyncio.wait([assignment] + ([deactivation] if deactivation else []))

        assert assignment.result().assigned_agent_id == agent.id
        assert deactivation is not None and deactivation.result().is_active is False

    assert await _tickets_assigned_to(session_factory, agent) == 1
