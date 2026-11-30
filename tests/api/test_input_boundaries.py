"""Inputs that pass a naive schema but break something underneath it.

Each test here is a bug that is common in FastAPI + PostgreSQL services:
a value that Pydantic accepts, which then crashes the database driver or a
library and surfaces as a 500 instead of a clean 4xx. Every test asserts
the status code the caller should get, so a regression shows up as a
failing test rather than as a stack trace in production.
"""

from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient

from src.models import Role, User

# One past the largest value a PostgreSQL INTEGER (int4) column can hold.
# asyncpg refuses to send it, so an unguarded id parameter becomes a 500.
INT4_OVERFLOW = 2**31

# 40 characters but 80 UTF-8 bytes. A character-count limit of 72 lets it
# through, and bcrypt (5.x) then raises on anything over 72 bytes.
LONG_NON_ASCII_PASSWORD = "é" * 40


# --- Integer ids outside the database's range ---------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", f"/tickets/{INT4_OVERFLOW}"),
        ("PATCH", f"/tickets/{INT4_OVERFLOW}"),
        ("POST", f"/tickets/{INT4_OVERFLOW}/resolution"),
        ("PATCH", f"/users/{INT4_OVERFLOW}"),
    ],
)
async def test_an_out_of_range_path_id_is_rejected_not_a_server_error(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    method: str,
    path: str,
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    body = {"decision": "accepted"} if path.endswith("/resolution") else {}

    response = await client.request(method, path, json=body, headers=auth_headers(admin))

    assert response.status_code == 422
    assert response.json()["errors"][0]["location"] == "path"


async def test_an_out_of_range_agent_filter_is_rejected_not_a_server_error(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1")

    response = await client.get(f"/tickets?assigned_agent_id={INT4_OVERFLOW}", headers=auth_headers(agent))

    assert response.status_code == 422


async def test_an_out_of_range_assigned_agent_in_a_body_is_rejected_not_a_server_error(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/tickets",
        json={
            "ticket_id": "123456789",
            "customer": "Acme",
            "priority": "low",
            "hours": "1.0",
            "assigned_agent_id": INT4_OVERFLOW,
        },
        headers=auth_headers(admin),
    )

    assert response.status_code == 422
    assert response.json()["errors"][0]["field"] == "assigned_agent_id"


async def test_a_page_far_past_the_end_is_rejected_not_a_server_error(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    # (page - 1) * page_size becomes the SQL OFFSET, a BIGINT. A page this
    # large overflows it.
    agent = await make_user(username="agent1")

    response = await client.get(f"/tickets?page={10**18}&page_size=100", headers=auth_headers(agent))

    assert response.status_code == 422


# --- Passwords measured in characters instead of bytes ------------------


async def test_creating_a_user_with_a_password_over_72_bytes_is_rejected(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/users",
        json={"username": "u", "email": "u@example.com", "password": LONG_NON_ASCII_PASSWORD, "role": "agent"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422
    assert response.json()["errors"][0]["field"] == "password"


async def test_a_password_of_exactly_72_bytes_is_accepted(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    # The boundary itself: 36 two-byte characters is 72 bytes, which bcrypt
    # handles, so the fix must not reject it.
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/users",
        json={"username": "u", "email": "u@example.com", "password": "é" * 36, "role": "agent"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 201


async def test_changing_to_a_password_over_72_bytes_is_rejected(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1", password="password123")

    response = await client.post(
        "/auth/change-password",
        json={"current_password": "password123", "new_password": LONG_NON_ASCII_PASSWORD},
        headers=auth_headers(agent),
    )

    assert response.status_code == 422


async def test_logging_in_with_a_password_over_72_bytes_fails_like_any_wrong_password(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
) -> None:
    # Login must not validate the password's length (that would tell a
    # caller something about the rules), but it must not crash either.
    await make_user(username="agent1", password="password123")

    for username in ("agent1", "nobody"):
        response = await client.post("/auth/login", json={"username": username, "password": LONG_NON_ASCII_PASSWORD})
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid username or password"}


async def test_a_wrong_current_password_over_72_bytes_is_a_400_not_a_server_error(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1", password="password123")

    response = await client.post(
        "/auth/change-password",
        json={"current_password": LONG_NON_ASCII_PASSWORD, "new_password": "another-password"},
        headers=auth_headers(agent),
    )

    assert response.status_code == 400


# --- Non-finite numbers -------------------------------------------------


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
async def test_non_finite_hours_are_rejected_on_create(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    value: str,
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/tickets",
        json={"ticket_id": "123456789", "customer": "Acme", "priority": "low", "hours": value},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422


@pytest.mark.parametrize("value", ["NaN", "Infinity"])
async def test_non_finite_hours_filter_is_rejected(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    value: str,
) -> None:
    agent = await make_user(username="agent1")

    response = await client.get(f"/tickets?hours={value}", headers=auth_headers(agent))

    assert response.status_code == 422


@pytest.mark.parametrize("value", ["1e1000000", "1e-100000", "40.5", "0.4", "1." + "0" * 2000 + "1"])
async def test_an_hours_filter_outside_the_valid_range_is_rejected_not_a_server_error(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    value: str,
) -> None:
    # 1e1000000 is finite, so Pydantic accepts it as a Decimal, but asyncpg
    # cannot encode its exponent as a PostgreSQL numeric.
    agent = await make_user(username="agent1")

    response = await client.get(f"/tickets?hours={value}", headers=auth_headers(agent))

    assert response.status_code == 422
    assert response.json()["errors"][0]["field"] == "hours"
    assert response.json()["errors"][0]["location"] == "query"


# --- Text length ----------------------------------------------------------


async def test_a_too_long_customer_gets_the_same_error_on_update_as_on_create(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    created = await client.post(
        "/tickets",
        json={"ticket_id": "123456789", "customer": "Acme", "priority": "low", "hours": "1.0"},
        headers=auth_headers(admin),
    )
    expected = {
        "detail": "Request validation failed",
        "errors": [{"field": "customer", "location": "body", "message": "String should have at most 30 characters"}],
    }

    on_create = await client.post(
        "/tickets",
        json={"ticket_id": "987654321", "customer": "a" * 31, "priority": "low", "hours": "1.0"},
        headers=auth_headers(admin),
    )
    on_update = await client.patch(
        f"/tickets/{created.json()['id']}", json={"customer": "a" * 31}, headers=auth_headers(admin)
    )

    assert on_create.status_code == on_update.status_code == 422
    assert on_create.json() == expected
    assert on_update.json() == expected


# --- Whitespace-only text -----------------------------------------------


# Python's str.strip() is the definition of whitespace here. It also removes
# the ASCII separator controls \x1c-\x1f, which pydantic's own
# strip_whitespace keeps, so a value made only of them would otherwise be
# stored as an invisible name.
WHITESPACE_ONLY = ["   ", "\t\n", "\x1f", "\x1c\x1d\x1e"]


@pytest.mark.parametrize("blank", WHITESPACE_ONLY)
async def test_a_whitespace_only_customer_is_rejected_as_blank_on_create_and_update(
    blank: str,
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    created = await client.post(
        "/tickets",
        json={"ticket_id": "123456789", "customer": "Acme", "priority": "low", "hours": "1.0"},
        headers=auth_headers(admin),
    )
    expected = {
        "detail": "Request validation failed",
        "errors": [{"field": "customer", "location": "body", "message": "must not be blank"}],
    }

    on_create = await client.post(
        "/tickets",
        json={"ticket_id": "987654321", "customer": blank, "priority": "low", "hours": "1.0"},
        headers=auth_headers(admin),
    )
    on_update = await client.patch(
        f"/tickets/{created.json()['id']}", json={"customer": blank}, headers=auth_headers(admin)
    )

    assert on_create.status_code == on_update.status_code == 422
    assert on_create.json() == expected
    assert on_update.json() == expected


@pytest.mark.parametrize("blank", WHITESPACE_ONLY)
async def test_a_whitespace_only_username_is_rejected_as_blank(
    blank: str,
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/users",
        json={"username": blank, "email": "new@example.com", "password": "password123", "role": "agent"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422
    assert response.json()["errors"] == [{"field": "username", "location": "body", "message": "must not be blank"}]


# --- NUL characters -----------------------------------------------------
# JSON allows "\u0000" in a string and Pydantic accepts it, but PostgreSQL
# text columns cannot store or even compare it, so the query itself fails.


async def test_a_nul_character_in_a_ticket_field_is_rejected(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/tickets",
        json={"ticket_id": "123456789", "customer": "Ac\u0000me", "priority": "low", "hours": "1.0"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422
    assert response.json()["errors"][0] == {
        "field": "customer",
        "location": "body",
        "message": "must not contain a NUL character",
    }


async def test_a_nul_character_in_a_login_username_is_rejected_before_any_lookup(client: AsyncClient) -> None:
    # A 422, not a 401: no username can contain NUL, so rejecting it reveals
    # nothing about which accounts exist.
    response = await client.post("/auth/login", json={"username": "ad\u0000min", "password": "password123"})

    assert response.status_code == 422
    assert response.json() == {
        "detail": "Request validation failed",
        "errors": [{"field": "username", "location": "body", "message": "must not contain a NUL character"}],
    }


async def test_a_nul_character_in_a_plain_text_body_field_is_rejected(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    # current_password is a plain str with no field-level NUL check. The
    # shared request base class must still catch it, so a field added later
    # without the check cannot reach bcrypt or the database.
    agent = await make_user(username="agent1")

    response = await client.post(
        "/auth/change-password",
        json={"current_password": "pass\u0000word", "new_password": "a-new-password"},
        headers=auth_headers(agent),
    )

    assert response.status_code == 422
    assert response.json() == {
        "detail": "Request validation failed",
        "errors": [{"field": "current_password", "location": "body", "message": "must not contain a NUL character"}],
    }


async def test_a_nul_character_in_any_query_parameter_is_rejected(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    # GET /users declares no query parameters at all. The app-wide check
    # still refuses the value, so a parameter added later is covered too.
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.get("/users?search=a%00b", headers=auth_headers(admin))

    assert response.status_code == 422
    assert response.json() == {
        "detail": "Request validation failed",
        "errors": [{"field": "search", "location": "query", "message": "must not contain a NUL character"}],
    }


async def test_a_nul_character_in_a_reset_email_is_rejected(client: AsyncClient) -> None:
    response = await client.post("/auth/password-reset/request", json={"email": "a\u0000@example.com"})

    assert response.status_code == 422


async def test_a_nul_character_in_a_query_filter_is_rejected(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1")

    response = await client.get("/tickets?customer=Ac%00me", headers=auth_headers(agent))

    assert response.status_code == 422
    assert response.json()["errors"][0]["location"] == "query"
