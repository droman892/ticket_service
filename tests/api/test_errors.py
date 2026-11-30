"""The error-body contract from requirements.md §4: every 422 is
{"detail": str, "errors": [{field, location, message}]}, whichever layer
(Pydantic or the app itself) rejected the request."""

from collections.abc import Awaitable, Callable

from httpx import AsyncClient

from src.models import Role, User

VALID_TICKET = {"ticket_id": "123456789", "customer": "Acme", "priority": "low", "hours": 1.5}


def _fields(response_json: dict[str, object]) -> dict[str, str]:
    errors = response_json["errors"]
    assert isinstance(errors, list)
    return {e["field"]: e["location"] for e in errors}


async def test_out_of_range_hours_fails_422_naming_the_field(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    """Acceptance criterion 6."""
    agent = await make_user(username="agent1")

    response = await client.post("/tickets", json={**VALID_TICKET, "hours": 41}, headers=auth_headers(agent))

    assert response.status_code == 422
    body = response.json()
    assert body["detail"] == "Request validation failed"
    assert _fields(body) == {"hours": "body"}
    assert set(body["errors"][0]) == {"field", "location", "message"}
    assert (await client.get("/tickets", headers=auth_headers(agent))).json()["total"] == 0


async def test_every_invalid_field_is_reported_not_just_the_first(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1")

    response = await client.post(
        "/tickets",
        json={"ticket_id": "12", "customer": "Acme", "priority": "urgent", "hours": 1.3},
        headers=auth_headers(agent),
    )

    assert response.status_code == 422
    assert _fields(response.json()) == {"ticket_id": "body", "priority": "body", "hours": "body"}


async def test_a_rejected_password_is_never_echoed_back(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/users",
        json={"username": "new", "email": "new@example.com", "password": "Xy7#q", "role": "agent"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422
    assert _fields(response.json()) == {"password": "body"}
    assert "Xy7#q" not in response.text


async def test_custom_validator_messages_drop_pydantics_prefix(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/users",
        json={"username": "new", "email": "not-an-email", "password": "a-real-password", "role": "agent"},
        headers=auth_headers(admin),
    )

    assert response.json()["errors"] == [
        {"field": "email", "location": "body", "message": "must be a valid email address"}
    ]


async def test_query_parameter_errors_report_their_location(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1")

    response = await client.get("/tickets", params={"page_size": 150}, headers=auth_headers(agent))

    assert response.status_code == 422
    assert _fields(response.json()) == {"page_size": "query"}


async def test_a_missing_body_is_reported_as_the_body_field(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1")

    response = await client.post("/tickets", headers=auth_headers(agent))

    assert response.status_code == 422
    assert _fields(response.json()) == {"body": "body"}


async def test_app_level_422_for_a_bad_assignee_uses_the_same_shape(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/tickets", json={**VALID_TICKET, "assigned_agent_id": 999_999}, headers=auth_headers(admin)
    )

    assert response.status_code == 422
    body = response.json()
    assert body["detail"] == "Request validation failed"
    assert body["errors"] == [
        {
            "field": "assigned_agent_id",
            "location": "body",
            "message": "assigned_agent_id 999999 does not reference an active agent",
        }
    ]


async def test_app_level_422_for_a_malformed_csv_uses_the_same_shape(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/tickets/import",
        files={"file": ("bad.csv", b"wrong,columns\nfoo,bar\n", "text/csv")},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422
    assert _fields(response.json()) == {"file": "file"}
