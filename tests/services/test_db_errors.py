from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import Priority, Ticket
from src.models.ticket import TICKET_ID_UNIQUE_INDEX
from src.services.db_errors import constraint_name


def _ticket(ticket_id: str = "123456789", hours: str = "1.0") -> Ticket:
    return Ticket(ticket_id=ticket_id, customer="Acme", priority=Priority.LOW, hours=Decimal(hours))


async def test_constraint_name_names_the_unique_index_a_duplicate_hits(db_session: AsyncSession) -> None:
    db_session.add(_ticket())
    await db_session.flush()
    db_session.add(_ticket())

    with pytest.raises(IntegrityError) as caught:
        await db_session.flush()

    # Also pins the constant the services compare against to the real index.
    assert constraint_name(caught.value) == TICKET_ID_UNIQUE_INDEX


async def test_constraint_name_names_a_violated_check_constraint(db_session: AsyncSession) -> None:
    db_session.add(_ticket(hours="100"))

    with pytest.raises(IntegrityError) as caught:
        await db_session.flush()

    assert constraint_name(caught.value) == "ck_tickets_hours_range"


def test_constraint_name_is_none_when_the_driver_error_is_not_chained() -> None:
    # Another driver, or a future dialect that stops chaining asyncpg's
    # error, must degrade to "unknown", not raise.
    exc = IntegrityError("INSERT ...", {}, Exception("duplicate key"))

    assert constraint_name(exc) is None
