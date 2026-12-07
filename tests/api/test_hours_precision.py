"""Hours values with far more digits than the column can hold.

An in-range value such as 1.000...0001 passes the 0.5..40 range check, so
the half-hour step check is what rejects it. That check must stay exact
(never round 1.000...0001 to 1.0) and must also stay cheap, because an
exact conversion of a value with hundreds of thousands of digits takes
seconds and blocks the event loop for every other request.
"""

import time
from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient
from pydantic import TypeAdapter, ValidationError

from src.models import Role, User
from src.schemas.ticket import Hours

# Exact conversion of 200k digits took about 2.4 s in the validator alone
# before the fix (0.7 s at 100k, growing with the square of the length). The
# bound is generous for a slow CI machine but far below that. Only the
# validator is timed, so routing, auth and the database can't make it flaky.
FAST_ENOUGH_SECONDS = 1.0


def _long_in_range_hours(digits: int) -> str:
    return "1." + "0" * digits + "1"


# A body has room for 200k digits under the 1 MB cap. A query string and a
# CSV field have their own, smaller limits (the HTTP client refuses a longer
# URL, and the csv module refuses a field over 131,072 characters).
LONG_BODY_HOURS = _long_in_range_hours(200_000)
LONG_QUERY_HOURS = _long_in_range_hours(30_000)
LONG_CSV_HOURS = _long_in_range_hours(130_000)

TOO_MANY_DIGITS = {"field": "hours", "location": "body", "message": "hours must have at most 8 digits"}

TICKET = {"ticket_id": "123456789", "customer": "Acme", "priority": "low"}


def test_the_hours_validator_rejects_a_very_long_value_quickly() -> None:
    adapter = TypeAdapter(Hours)

    started = time.perf_counter()
    with pytest.raises(ValidationError, match="at most 8 digits"):
        adapter.validate_python(LONG_BODY_HOURS)
    elapsed = time.perf_counter() - started

    assert elapsed < FAST_ENOUGH_SECONDS


async def test_a_very_long_hours_value_on_create_is_rejected(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1")

    response = await client.post("/tickets", json={**TICKET, "hours": LONG_BODY_HOURS}, headers=auth_headers(agent))

    assert response.status_code == 422
    assert response.json()["errors"] == [TOO_MANY_DIGITS]


async def test_a_very_long_hours_value_on_update_is_rejected(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1")
    headers = auth_headers(agent)
    created = (await client.post("/tickets", json={**TICKET, "hours": "1.0"}, headers=headers)).json()

    response = await client.patch(f"/tickets/{created['id']}", json={"hours": LONG_BODY_HOURS}, headers=headers)

    assert response.status_code == 422
    assert response.json()["errors"] == [TOO_MANY_DIGITS]


async def test_a_very_long_hours_filter_is_rejected(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1")

    response = await client.get("/tickets", params={"hours": LONG_QUERY_HOURS}, headers=auth_headers(agent))

    assert response.status_code == 422
    assert response.json()["errors"] == [{**TOO_MANY_DIGITS, "location": "query"}]


async def test_an_hours_filter_off_a_half_hour_step_is_rejected_not_an_empty_page(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    # FR11: the filter follows the ticket hours rules, so a value no ticket
    # could ever hold is a caller's mistake worth reporting.
    agent = await make_user(username="agent1")

    response = await client.get("/tickets", params={"hours": "1.3"}, headers=auth_headers(agent))

    assert response.status_code == 422
    assert response.json()["errors"] == [
        {"field": "hours", "location": "query", "message": "hours must be in increments of 0.5"}
    ]


async def test_a_very_long_hours_value_in_an_import_row_is_rejected(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    content = f"ticket_id,customer,priority,status,hours\n111111111,Acme,low,new,{LONG_CSV_HOURS}\n"

    response = await client.post(
        "/tickets/import",
        files={"file": ("tickets.csv", content.encode(), "text/csv")},
        headers=auth_headers(admin),
    )

    assert response.status_code == 200
    assert response.json() == {
        "total": 1,
        "inserted": 0,
        "updated": 0,
        "skipped": 1,
        "errors": [{"row_number": 2, "ticket_id": "111111111", "reason": "hours: hours must have at most 8 digits"}],
    }


@pytest.mark.parametrize("value", ["1.0000001", "1.5000001", "39.999999"])
async def test_a_value_just_off_a_half_hour_step_is_rejected_not_rounded(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    value: str,
) -> None:
    # Within the digit cap, so only an exact step check can reject these.
    # Decimal arithmetic at a low precision would round them onto a step.
    agent = await make_user(username="agent1")

    response = await client.post("/tickets", json={**TICKET, "hours": value}, headers=auth_headers(agent))

    assert response.status_code == 422
    assert response.json()["errors"] == [
        {"field": "hours", "location": "body", "message": "hours must be in increments of 0.5"}
    ]


@pytest.mark.parametrize(
    ("value", "stored"),
    [("0.5", "0.5"), ("2", "2.0"), ("2.50", "2.5"), ("2.500", "2.5"), ("40", "40.0"), ("40.000000", "40.0")],
)
async def test_ordinary_hours_values_are_still_accepted(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    value: str,
    stored: str,
) -> None:
    agent = await make_user(username="agent1")

    response = await client.post("/tickets", json={**TICKET, "hours": value}, headers=auth_headers(agent))

    assert response.status_code == 201
    assert response.json()["hours"] == stored
