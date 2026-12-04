from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Role, Ticket, TicketResolution, User
from ..models.ticket import TICKET_ID_UNIQUE_INDEX
from ..repositories import ticket_repository, user_repository
from ..schemas.ticket import ResolutionCreate, TicketCreate, TicketUpdate
from .db_errors import constraint_name
from .ticket_lifecycle import (
    check_assignment,
    check_status_change,
    ensure_editable,
    status_after_decision,
)


class DuplicateTicketIdError(Exception):
    def __init__(self, ticket_id: str, existing_id: int | None) -> None:
        self.ticket_id = ticket_id
        self.existing_id = existing_id


class InvalidAssignedAgentError(Exception):
    pass


async def _validate_assigned_agent(session: AsyncSession, agent_id: int) -> None:
    # Active as well as an agent: a deactivated agent can't log in, so a
    # ticket handed to them could only sit there (FR21 covers tickets they
    # already held, not new assignments).
    #
    # FOR SHARE, because a plain read could see the agent as active while a
    # deactivation is about to commit, and the ticket would then go to an
    # agent who can no longer log in. The share lock waits for an open
    # deactivation (which holds the row FOR NO KEY UPDATE) and, under READ
    # COMMITTED, re-reads the version it committed. A deactivation that
    # starts later waits until this ticket commits, and the ticket then
    # stays with the agent like any other they held (FR21). A deactivation
    # touches only its own user row, never tickets, so neither side can end
    # up waiting on the other. The lock also briefly holds up any other
    # update of the agent's row, such as a password change, until this
    # transaction commits. PostgreSQL lets new share locks through while an
    # update waits, so a steady stream of overlapping assignments to one
    # agent could delay that agent's deactivation. Assignment transactions
    # are short, so the wait ends as soon as they stop overlapping.
    user = await user_repository.get_by_id_for_share(session, agent_id)
    if user is None or user.role is not Role.AGENT or not user.is_active:
        raise InvalidAssignedAgentError(f"assigned_agent_id {agent_id} does not reference an active agent")


async def create_ticket(session: AsyncSession, data: TicketCreate) -> Ticket:
    if data.assigned_agent_id is not None:
        await _validate_assigned_agent(session, data.assigned_agent_id)

    ticket = Ticket(
        ticket_id=data.ticket_id,
        customer=data.customer,
        priority=data.priority,
        status=data.status,
        hours=data.hours,
        assigned_agent_id=data.assigned_agent_id,
    )
    session.add(ticket)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        # Only the ticket_id unique index means "already exists". Any other
        # constraint is a bug or a rule the schema doesn't mirror, and a 409
        # for it would send the caller looking for a ticket that isn't there.
        if constraint_name(exc) != TICKET_ID_UNIQUE_INDEX:
            raise
        # Looked up after the failed insert, not before: the unique
        # constraint stays the real guard, and this query only enriches
        # the error for the caller.
        existing = await ticket_repository.get_by_ticket_id(session, data.ticket_id)
        raise DuplicateTicketIdError(data.ticket_id, existing.id if existing else None) from exc

    await session.commit()
    await session.refresh(ticket)
    return ticket


async def update_ticket(session: AsyncSession, ticket: Ticket, data: TicketUpdate) -> Ticket:
    ensure_editable(ticket)

    fields_set = data.model_fields_set

    # Every rule is checked before any field is applied, so a rejected
    # PATCH leaves every field untouched, not partially applied. The
    # lifecycle rules judge the ticket as it will be after this update,
    # e.g. assigning an agent and moving new -> open in one request is fine.
    status_after = data.status if "status" in fields_set and data.status is not None else ticket.status
    agent_after = data.assigned_agent_id if "assigned_agent_id" in fields_set else ticket.assigned_agent_id
    check_status_change(ticket.status, status_after, has_agent=agent_after is not None)
    check_assignment(status_after, has_agent=agent_after is not None)

    if "assigned_agent_id" in fields_set and data.assigned_agent_id is not None:
        await _validate_assigned_agent(session, data.assigned_agent_id)

    if "customer" in fields_set:
        ticket.customer = data.customer  # type: ignore[assignment]
    if "priority" in fields_set:
        ticket.priority = data.priority  # type: ignore[assignment]
    if "status" in fields_set:
        ticket.status = data.status  # type: ignore[assignment]
    if "hours" in fields_set:
        ticket.hours = data.hours  # type: ignore[assignment]
    if "assigned_agent_id" in fields_set:
        # Explicit null here means "unassign" and must be applied — unlike
        # the fields above, None is a meaningful value for this one, not
        # just "field omitted" (that distinction is exactly what
        # model_fields_set is for).
        ticket.assigned_agent_id = data.assigned_agent_id

    await session.commit()
    await session.refresh(ticket)
    return ticket


async def record_resolution(session: AsyncSession, ticket: Ticket, data: ResolutionCreate, decided_by: User) -> Ticket:
    """Accept closes the ticket. Reject reopens it as in_progress, and the
    note says what still needs fixing. Both are stored, so the history of
    attempts survives after the ticket finally closes."""
    ticket.status = status_after_decision(ticket, data.decision)
    session.add(
        TicketResolution(ticket_id=ticket.id, decision=data.decision, note=data.note, decided_by_id=decided_by.id)
    )
    # One commit for both, so a ticket can never change status without
    # its decision being recorded, or the other way round.
    await session.commit()
    await session.refresh(ticket)
    return ticket
