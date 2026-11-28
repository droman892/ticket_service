from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from ..models import Priority, Status, Ticket
from ..schemas.ticket import SortField, SortOrder

_SORTABLE_COLUMNS: dict[SortField, InstrumentedAttribute[Any]] = {
    "ticket_id": Ticket.ticket_id,
    "customer": Ticket.customer,
    "priority": Ticket.priority,
    "status": Ticket.status,
    "hours": Ticket.hours,
    "assigned_agent_id": Ticket.assigned_agent_id,
    "created_at": Ticket.created_at,
    "updated_at": Ticket.updated_at,
}


async def get_by_id(session: AsyncSession, ticket_id: int) -> Ticket | None:
    return await session.get(Ticket, ticket_id)


async def get_by_id_for_update(session: AsyncSession, ticket_id: int) -> Ticket | None:
    """Loads the ticket and locks its row until the transaction ends.

    Every write path reads the ticket, checks rules against what it read
    (ownership, status), then writes. Without the lock, a second request
    can commit between that check and the write, and the first request
    then acts on a ticket that no longer looks the way it checked: two
    contradictory resolution decisions both apply, or an agent edits a
    ticket that was reassigned away from them. With it, the second request
    waits here and then reads the committed state.

    populate_existing refreshes a copy the session may already hold, so
    the checks never run against a stale in-memory version."""
    result = await session.execute(
        select(Ticket).where(Ticket.id == ticket_id).with_for_update().execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def get_by_ticket_id(session: AsyncSession, ticket_id: str) -> Ticket | None:
    result = await session.execute(select(Ticket).where(Ticket.ticket_id == ticket_id))
    return result.scalar_one_or_none()


async def get_many_by_ticket_id(
    session: AsyncSession, ticket_ids: list[str], *, for_update: bool = False
) -> dict[str, Ticket]:
    """One query for however many tickets a whole CSV import needs, instead
    of one query per row, which matters for the 10,000-row NFR. Returns
    full rows (not just ids) because update mode changes them in place.

    for_update locks the rows (see get_by_id_for_update), for an import
    that changes them. ORDER BY id makes every caller lock rows in the same
    order, so two overlapping imports wait for each other instead of
    deadlocking."""
    if not ticket_ids:
        return {}
    statement = select(Ticket).where(Ticket.ticket_id.in_(ticket_ids))
    if for_update:
        statement = statement.order_by(Ticket.id).with_for_update().execution_options(populate_existing=True)
    result = await session.execute(statement)
    return {ticket.ticket_id: ticket for ticket in result.scalars().all()}


async def list_tickets(
    session: AsyncSession,
    *,
    ticket_id: str | None,
    customer: str | None,
    priority: Priority | None,
    status: Status | None,
    hours: Decimal | None,
    assigned_agent_id: int | None,
    sort: SortField,
    order: SortOrder,
    page: int,
    page_size: int,
) -> tuple[list[Ticket], int]:
    filters: list[ColumnElement[bool]] = []
    if ticket_id is not None:
        filters.append(Ticket.ticket_id == ticket_id)
    if customer is not None:
        filters.append(Ticket.customer == customer)
    if priority is not None:
        filters.append(Ticket.priority == priority)
    if status is not None:
        filters.append(Ticket.status == status)
    if hours is not None:
        filters.append(Ticket.hours == hours)
    if assigned_agent_id is not None:
        filters.append(Ticket.assigned_agent_id == assigned_agent_id)

    count_stmt = select(func.count()).select_from(Ticket).where(*filters)
    total = (await session.execute(count_stmt)).scalar_one()

    sort_column = _SORTABLE_COLUMNS[sort]
    ordering = sort_column.desc() if order == "desc" else sort_column.asc()
    # Ticket.id is always the final tiebreaker (never itself user-facing as
    # a sort key — FR11 excludes it) so pagination stays stable when the
    # chosen sort field has duplicate values across many rows.
    items_stmt = (
        select(Ticket)
        .where(*filters)
        .order_by(ordering, Ticket.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = list((await session.execute(items_stmt)).scalars().all())

    return items, total


async def get_summary(session: AsyncSession) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    status_rows = (await session.execute(select(Ticket.status, func.count()).group_by(Ticket.status))).all()
    priority_rows = (await session.execute(select(Ticket.priority, func.count()).group_by(Ticket.priority))).all()
    customer_rows = (await session.execute(select(Ticket.customer, func.count()).group_by(Ticket.customer))).all()

    return (
        {row[0].value: row[1] for row in status_rows},
        {row[0].value: row[1] for row in priority_rows},
        {row[0]: row[1] for row in customer_rows},
    )
