from collections.abc import Awaitable, Callable
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import Priority, Role, Status, TicketResolution, User
from src.schemas.ticket import ResolutionCreate, TicketCreate, TicketUpdate
from src.services.ticket_lifecycle import InvalidTransitionError, TicketNotEditableError
from src.services.ticket_service import (
    DuplicateTicketIdError,
    InvalidAssignedAgentError,
    create_ticket,
    record_resolution,
    update_ticket,
)

VALID_CREATE = TicketCreate(ticket_id="123456789", customer="Acme", priority=Priority.LOW, hours=Decimal("1.5"))


async def test_create_ticket_succeeds_and_starts_as_new(db_session: AsyncSession) -> None:
    ticket = await create_ticket(db_session, VALID_CREATE)

    assert ticket.id is not None
    assert ticket.status is Status.NEW
    assert ticket.assigned_agent_id is None


async def test_create_ticket_rejects_a_duplicate_ticket_id(db_session: AsyncSession) -> None:
    await create_ticket(db_session, VALID_CREATE)

    with pytest.raises(DuplicateTicketIdError):
        await create_ticket(db_session, VALID_CREATE)


async def test_create_ticket_lets_a_violation_of_another_constraint_propagate(db_session: AsyncSession) -> None:
    # Only a clash on the ticket_id unique index means "already exists".
    # TicketCreate mirrors every other constraint, so no request reaches
    # this path today. model_construct skips that validation to stand in
    # for a constraint the schema doesn't mirror, which must surface as an
    # error, not as a misleading 409.
    data = TicketCreate.model_construct(**{**dict(VALID_CREATE), "hours": Decimal("100")})

    with pytest.raises(IntegrityError, match="ck_tickets_hours_range"):
        await create_ticket(db_session, data)


async def test_create_ticket_can_assign_to_a_real_agent(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)

    ticket = await create_ticket(db_session, VALID_CREATE.model_copy(update={"assigned_agent_id": agent.id}))

    assert ticket.assigned_agent_id == agent.id


async def test_create_ticket_rejects_an_unknown_assigned_agent_id(db_session: AsyncSession) -> None:
    with pytest.raises(InvalidAssignedAgentError):
        await create_ticket(db_session, VALID_CREATE.model_copy(update={"assigned_agent_id": 999_999}))


async def test_create_ticket_rejects_assigning_to_an_admin(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    with pytest.raises(InvalidAssignedAgentError):
        await create_ticket(db_session, VALID_CREATE.model_copy(update={"assigned_agent_id": admin.id}))


async def test_update_ticket_applies_given_fields(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    ticket = await create_ticket(db_session, VALID_CREATE.model_copy(update={"assigned_agent_id": agent.id}))

    updated = await update_ticket(db_session, ticket, TicketUpdate(status=Status.OPEN, hours=Decimal("2.0")))

    assert updated.status is Status.OPEN
    assert updated.hours == Decimal("2.0")
    assert updated.customer == "Acme"  # untouched


async def test_update_ticket_can_unassign_with_explicit_null(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    ticket = await create_ticket(db_session, VALID_CREATE.model_copy(update={"assigned_agent_id": agent.id}))

    updated = await update_ticket(db_session, ticket, TicketUpdate(assigned_agent_id=None))

    assert updated.assigned_agent_id is None


async def test_update_ticket_rejects_reassigning_to_an_unknown_agent(db_session: AsyncSession) -> None:
    ticket = await create_ticket(db_session, VALID_CREATE)

    with pytest.raises(InvalidAssignedAgentError):
        await update_ticket(db_session, ticket, TicketUpdate(assigned_agent_id=999_999))


async def test_update_ticket_on_a_closed_ticket_is_rejected(db_session: AsyncSession) -> None:
    ticket = await create_ticket(db_session, VALID_CREATE)
    # Set directly: reaching closed through the API is covered in the API tests.
    ticket.status = Status.CLOSED
    await db_session.flush()

    with pytest.raises(TicketNotEditableError):
        await update_ticket(db_session, ticket, TicketUpdate(customer="New Name"))


async def test_update_ticket_rejects_a_disallowed_move_before_changing_anything(db_session: AsyncSession) -> None:
    ticket = await create_ticket(db_session, VALID_CREATE)

    with pytest.raises(InvalidTransitionError):
        await update_ticket(db_session, ticket, TicketUpdate(status=Status.RESOLVED, customer="New Name"))

    assert (ticket.status, ticket.customer) == (Status.NEW, "Acme")


async def test_record_resolution_stores_the_decision_and_moves_the_ticket(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    ticket = await create_ticket(db_session, VALID_CREATE.model_copy(update={"assigned_agent_id": agent.id}))
    ticket.status = Status.RESOLVED
    await db_session.flush()

    updated = await record_resolution(
        db_session, ticket, ResolutionCreate(decision="rejected", note="still broken"), agent
    )

    assert updated.status is Status.IN_PROGRESS
    stored = (await db_session.execute(select(TicketResolution))).scalar_one()
    assert (stored.ticket_id, stored.note, stored.decided_by_id) == (ticket.id, "still broken", agent.id)
