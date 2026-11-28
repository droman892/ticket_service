"""Read-then-write races (time-of-check to time-of-use bugs).

Each test sends two requests at once that both read the same row and then
write based on what they read. Every rule they check passes for each
request on its own, so only concurrent execution exposes the bug. The
`overlap` helper makes the interleaving deterministic instead of relying
on timing luck.
"""

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.api import tickets as tickets_api
from src.api import users as users_api
from src.config import get_settings
from src.core.security import create_access_token, verify_password
from src.models import Role, Status, Ticket, TicketResolution, User
from src.repositories import password_reset_token_repository
from src.services import password_reset_service
from src.services.password_reset_service import issue_reset_code

from .conftest import overlap


def _headers(user: User) -> dict[str, str]:
    token = create_access_token(
        user_id=user.id, role=user.role.value, token_version=user.token_version, settings=get_settings()
    )
    return {"Authorization": f"Bearer {token}"}


async def _make_ticket(
    session_factory: async_sessionmaker[AsyncSession], *, status: Status, agent: User | None
) -> Ticket:
    async with session_factory() as session:
        ticket = Ticket(
            ticket_id="123456789",
            customer="Acme",
            priority="low",
            status=status,
            hours=1,
            assigned_agent_id=agent.id if agent else None,
        )
        session.add(ticket)
        await session.commit()
        return ticket


async def test_two_decisions_on_one_resolved_ticket_cannot_both_apply(
    live_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The agent rejects the fix while an admin accepts it. Without a lock
    # both read "resolved", both pass the check, and the later commit wins:
    # a ticket can be closed and then silently reopened, breaking the rule
    # that closed is final, and two contradictory decisions are recorded.
    agent = await make_committed_user(username="agent1")
    admin = await make_committed_user(username="admin1", role=Role.ADMIN)
    ticket = await _make_ticket(session_factory, status=Status.RESOLVED, agent=agent)
    monkeypatch.setattr(tickets_api, "record_resolution", overlap(tickets_api.record_resolution))

    accept, reject = await asyncio.gather(
        live_client.post(f"/tickets/{ticket.id}/resolution", json={"decision": "accepted"}, headers=_headers(admin)),
        live_client.post(
            f"/tickets/{ticket.id}/resolution",
            json={"decision": "rejected", "note": "still broken"},
            headers=_headers(agent),
        ),
    )

    assert sorted([accept.status_code, reject.status_code]) == [200, 409]
    async with session_factory() as session:
        decisions = (await session.execute(select(func.count()).select_from(TicketResolution))).scalar_one()
        stored = await session.get(Ticket, ticket.id)
    assert decisions == 1
    winner = accept if accept.status_code == 200 else reject
    assert stored is not None and stored.status.value == winner.json()["status"]


async def test_an_agent_cannot_edit_a_ticket_reassigned_away_from_them_mid_request(
    live_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The ownership check runs on the row as first read. If the admin's
    # reassignment commits between that read and the agent's write, the
    # agent edits a ticket that is no longer theirs.
    agent1 = await make_committed_user(username="agent1")
    agent2 = await make_committed_user(username="agent2")
    admin = await make_committed_user(username="admin1", role=Role.ADMIN)
    ticket = await _make_ticket(session_factory, status=Status.IN_PROGRESS, agent=agent1)
    monkeypatch.setattr(tickets_api, "update_ticket", overlap(tickets_api.update_ticket))

    reassign, edit = await asyncio.gather(
        live_client.patch(f"/tickets/{ticket.id}", json={"assigned_agent_id": agent2.id}, headers=_headers(admin)),
        live_client.patch(f"/tickets/{ticket.id}", json={"hours": "5.0"}, headers=_headers(agent1)),
    )

    assert reassign.status_code == 200
    async with session_factory() as session:
        stored = await session.get(Ticket, ticket.id)
    assert stored is not None and stored.assigned_agent_id == agent2.id
    if edit.status_code == 200:
        # Only acceptable if the agent's edit was fully applied first,
        # while the ticket was still theirs.
        pytest.fail("agent1's edit was applied to a ticket already reassigned to agent2")
    assert edit.status_code == 403
    assert stored.hours == 1


async def test_a_reset_code_redeemed_twice_at_once_works_only_once(
    live_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # FR25: a code works once. Two confirms that both read the token as
    # unused before either marks it used would both succeed, so a leaked
    # code could still be used after the owner redeemed it.
    agent = await make_committed_user(username="agent1")
    async with session_factory() as session:
        issued = await issue_reset_code(session, agent.email, get_settings())
    assert issued is not None
    monkeypatch.setattr(
        password_reset_service.password_reset_token_repository,
        "get_by_token_hash_for_update",
        overlap(password_reset_token_repository.get_by_token_hash_for_update, after=True),
    )

    first, second = await asyncio.gather(
        live_client.post("/auth/password-reset/confirm", json={"code": issued.code, "new_password": "first-password"}),
        live_client.post("/auth/password-reset/confirm", json={"code": issued.code, "new_password": "second-password"}),
    )

    assert sorted([first.status_code, second.status_code]) == [204, 400]
    async with session_factory() as session:
        stored = await session.get(User, agent.id)
    assert stored is not None
    winning_password = "first-password" if first.status_code == 204 else "second-password"
    assert verify_password(winning_password, stored.password_hash)
    assert stored.token_version == 1


async def test_two_admins_demoting_each_other_at_once_leave_one_admin(
    live_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each request alone sees another active admin and is allowed. Run
    # together without a lock, both pass and no admin is left.
    admin1 = await make_committed_user(username="admin1", role=Role.ADMIN)
    admin2 = await make_committed_user(username="admin2", role=Role.ADMIN)
    monkeypatch.setattr(users_api, "update_user", overlap(users_api.update_user))

    first, second = await asyncio.gather(
        live_client.patch(f"/users/{admin2.id}", json={"role": "agent"}, headers=_headers(admin1)),
        live_client.patch(f"/users/{admin1.id}", json={"role": "agent"}, headers=_headers(admin2)),
    )

    statuses = sorted([first.status_code, second.status_code])
    async with session_factory() as session:
        admins = (
            await session.execute(
                select(func.count()).select_from(User).where(User.role == Role.ADMIN, User.is_active.is_(True))
            )
        ).scalar_one()
    assert admins == 1
    # The second request fails either on the last-admin rule (409) or
    # because the first demoted its caller, whose token then lacks the role.
    assert statuses[0] == 200 and statuses[1] in (403, 409)


async def test_two_creates_with_the_same_ticket_id_at_once_give_one_201_and_one_409(
    live_client: AsyncClient,
    make_committed_user: Callable[..., Awaitable[User]],
) -> None:
    # Guards the unique constraint path: a check-then-insert with no
    # constraint would let both in, and a constraint with no handler
    # would turn the loser into a 500.
    admin = await make_committed_user(username="admin1", role=Role.ADMIN)
    body = {"ticket_id": "123456789", "customer": "Acme", "priority": "low", "hours": "1.0"}

    first, second = await asyncio.gather(
        live_client.post("/tickets", json=body, headers=_headers(admin)),
        live_client.post("/tickets", json=body, headers=_headers(admin)),
    )

    assert sorted([first.status_code, second.status_code]) == [201, 409]
