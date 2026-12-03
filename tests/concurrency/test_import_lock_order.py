"""Two imports that insert the same new tickets must not deadlock.

Inserting a row locks its unique ticket_id index entry until the
transaction ends. Inserted in file order, two imports of the same new ids
in opposite orders could each hold the id the other needs next, and
PostgreSQL would abort one with a deadlock. That is not an IntegrityError,
so the import's retry can't absorb it and the request fails with a 500.
The import inserts in ticket_id order, so the second one waits for the
first, then hits the unique constraint, and its retry reports the rows as
existing tickets.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.models import Role, Ticket, User

_DROP_RENDEZVOUS = [
    "DROP TRIGGER IF EXISTS test_import_rendezvous ON tickets",
    "DROP FUNCTION IF EXISTS test_import_rendezvous()",
    "DROP SEQUENCE IF EXISTS test_import_rendezvous_arrivals",
]

# Fires before every ticket row is inserted. Before a transaction's second
# row it counts itself in on a sequence, which every transaction sees at
# once because sequences ignore transactions, and waits until both imports
# are there. So both have inserted their first row, and hold its index
# lock, before either inserts its second. The row count lives in a
# transaction-local setting, so each retry attempt starts again from zero.
# The wait gives up after 2 seconds. Once the insert order is consistent the
# second import blocks on the first's row before it can arrive, so the
# fixed code spends that long here.
_CREATE_RENDEZVOUS = [
    "CREATE SEQUENCE test_import_rendezvous_arrivals",
    """
    CREATE FUNCTION test_import_rendezvous() RETURNS trigger AS $$
    DECLARE
        row_count int := coalesce(nullif(current_setting('test.import_rows', true), ''), '0')::int + 1;
        deadline timestamptz := clock_timestamp() + interval '2 seconds';
    BEGIN
        PERFORM set_config('test.import_rows', row_count::text, true);
        IF row_count = 2 THEN
            PERFORM nextval('test_import_rendezvous_arrivals');
            WHILE (SELECT last_value FROM test_import_rendezvous_arrivals) < 2
                  AND clock_timestamp() < deadline LOOP
                PERFORM pg_sleep(0.01);
            END LOOP;
        END IF;
        RETURN NEW;
    END
    $$ LANGUAGE plpgsql
    """,
    """
    CREATE TRIGGER test_import_rendezvous BEFORE INSERT ON tickets
    FOR EACH ROW EXECUTE FUNCTION test_import_rendezvous()
    """,
]


@pytest_asyncio.fixture
async def insert_rendezvous(engine: AsyncEngine) -> AsyncIterator[None]:
    async with engine.begin() as connection:
        for statement in [*_DROP_RENDEZVOUS, *_CREATE_RENDEZVOUS]:
            await connection.execute(text(statement))
    yield
    async with engine.begin() as connection:
        for statement in _DROP_RENDEZVOUS:
            await connection.execute(text(statement))


def _csv(*ticket_ids: str) -> bytes:
    rows = "".join(f"{ticket_id},Acme,low,new,1.5\n" for ticket_id in ticket_ids)
    return f"ticket_id,customer,priority,status,hours\n{rows}".encode()


async def test_two_imports_of_the_same_new_tickets_in_opposite_orders_do_not_deadlock(
    live_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    make_committed_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    insert_rendezvous: None,
) -> None:
    admin = await make_committed_user(username="admin1", role=Role.ADMIN)
    headers = auth_headers(admin)

    forward, backward = await asyncio.gather(
        live_client.post(
            "/tickets/import",
            files={"file": ("a.csv", _csv("111111111", "222222222"), "text/csv")},
            headers=headers,
        ),
        live_client.post(
            "/tickets/import",
            files={"file": ("b.csv", _csv("222222222", "111111111"), "text/csv")},
            headers=headers,
        ),
    )

    assert [forward.status_code, backward.status_code] == [200, 200]
    # One import inserts both tickets. The other waits for it, then its
    # retry finds both and reports each row as an existing ticket.
    winner, loser = (forward, backward) if forward.json()["inserted"] == 2 else (backward, forward)
    assert winner.json() == {"total": 2, "inserted": 2, "updated": 0, "skipped": 0, "errors": []}
    duplicate = "duplicate ticket_id: already exists (use mode=update to change it)"
    loser_ids = ["111111111", "222222222"] if loser is forward else ["222222222", "111111111"]
    assert loser.json() == {
        "total": 2,
        "inserted": 0,
        "updated": 0,
        "skipped": 2,
        "errors": [
            {"row_number": 2, "ticket_id": loser_ids[0], "reason": duplicate},
            {"row_number": 3, "ticket_id": loser_ids[1], "reason": duplicate},
        ],
    }
    async with session_factory() as check:
        stored = (await check.scalars(select(Ticket.ticket_id).order_by(Ticket.ticket_id))).all()
    assert stored == ["111111111", "222222222"]
