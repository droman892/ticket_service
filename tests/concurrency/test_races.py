"""Read-then-write races (time-of-check to time-of-use bugs).

Each test sends two requests at once that both read the same row and then
write based on what they read. Every rule they check passes for each
request on its own, so only concurrent execution exposes the bug. The
`overlap` helper makes the interleaving deterministic instead of relying
on timing luck.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.api import tickets as tickets_api
from src.api import users as users_api
from src.config import get_settings
from src.core.security import create_access_token, verify_password
from src.models import Role, Status, Ticket, TicketResolution, User
from src.repositories import password_reset_token_repository, ticket_repository
from src.schemas.user import UserUpdate
from src.services import password_reset_service
from src.services.password_reset_service import issue_reset_code
from src.services.user_service import LastAdminError, update_user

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


async def test_a_stale_read_of_the_target_cannot_deactivate_the_last_admin(
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
) -> None:
    # The PATCH /users/{id} handler loads its target before taking any
    # lock. Here that read happens while B is still an agent, then another
    # transaction makes B the only active admin. Deciding on the stale read
    # would treat the change as "deactivate an agent" and leave no admin.
    admin_a = await make_committed_user(username="admin_a", role=Role.ADMIN)
    agent_b = await make_committed_user(username="agent_b")

    async with session_factory() as request_session:
        stale_b = await request_session.get(User, agent_b.id)
        assert stale_b is not None and stale_b.role is Role.AGENT

        async with session_factory() as other:
            b = await other.get(User, agent_b.id)
            a = await other.get(User, admin_a.id)
            assert a is not None and b is not None
            b.role = Role.ADMIN
            a.is_active = False
            await other.commit()

        with pytest.raises(LastAdminError):
            await update_user(request_session, stale_b, UserUpdate(is_active=False))

    async with session_factory() as check:
        active_admins = await check.scalar(
            select(func.count()).select_from(User).where(User.role == Role.ADMIN, User.is_active.is_(True))
        )
    assert active_admins == 1


async def test_a_ticket_created_during_an_import_is_reported_as_a_duplicate_row_not_a_500(
    live_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The import checks which ticket_ids exist, then inserts the new ones.
    # A ticket committed by another request in between used to reach the
    # unique constraint at commit as an unhandled IntegrityError.
    admin = await make_committed_user(username="admin1", role=Role.ADMIN)
    real_lookup = ticket_repository.get_many_by_ticket_id
    calls = 0

    async def lookup_then_concurrent_insert(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        found = await real_lookup(*args, **kwargs)
        if calls == 1:
            async with session_factory() as other:
                other.add(Ticket(ticket_id="222222222", customer="Other", priority="low", status=Status.NEW, hours=1))
                await other.commit()
        return found

    monkeypatch.setattr(ticket_repository, "get_many_by_ticket_id", lookup_then_concurrent_insert)
    content = b"ticket_id,customer,priority,status,hours\n111111111,Acme,low,new,1.5\n222222222,Acme,low,new,2.0\n"

    response = await live_client.post(
        "/tickets/import", files={"file": ("t.csv", content, "text/csv")}, headers=_headers(admin)
    )

    assert response.status_code == 200
    assert response.json() == {
        "total": 2,
        "inserted": 1,
        "updated": 0,
        "skipped": 1,
        "errors": [
            {
                "row_number": 3,
                "ticket_id": "222222222",
                "reason": "duplicate ticket_id: already exists (use mode=update to change it)",
            }
        ],
    }
    async with session_factory() as check:
        customers = (await check.scalars(select(Ticket.customer).order_by(Ticket.ticket_id))).all()
    assert customers == ["Acme", "Other"]
