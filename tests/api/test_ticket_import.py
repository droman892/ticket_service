from collections.abc import AsyncIterator, Awaitable, Callable
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.main import app
from src.models import Priority, Role, Status, Ticket, User
from src.services import ticket_import_service

HEADER = "ticket_id,customer,priority,status,hours\n"


def _csv_file(*rows: str) -> dict[str, tuple[str, bytes, str]]:
    content = (HEADER + "\n".join(rows)).encode("utf-8")
    return {"file": ("tickets.csv", content, "text/csv")}


async def test_admin_can_import_a_valid_csv(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/tickets/import",
        files=_csv_file("111111111,Acme,low,new,1.5", "222222222,Globex,high,new,4.0"),
        headers=auth_headers(admin),
    )

    assert response.status_code == 200
    body = response.json()
    assert body == {"total": 2, "inserted": 2, "updated": 0, "skipped": 0, "errors": []}


async def test_agent_cannot_import(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.post(
        "/tickets/import", files=_csv_file("111111111,Acme,low,new,1.5"), headers=auth_headers(agent)
    )

    assert response.status_code == 403


async def test_unauthenticated_cannot_import(client: AsyncClient) -> None:
    response = await client.post("/tickets/import", files=_csv_file("111111111,Acme,low,new,1.5"))

    assert response.status_code == 401


async def test_malformed_csv_header_fails_422(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/tickets/import",
        files={"file": ("bad.csv", b"wrong,columns\nfoo,bar\n", "text/csv")},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422


@pytest.mark.parametrize("where", ["row", "header"])
async def test_a_field_too_long_for_the_csv_parser_fails_422(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    where: str,
) -> None:
    # Python's csv module refuses a field over 131,072 characters with its
    # own error. Under the 5 MB cap that is a malformed file, not a 500.
    admin = await make_user(username="admin1", role=Role.ADMIN)
    long_field = "x" * 140_000
    if where == "row":
        content = HEADER + f"111111111,{long_field},low,new,1.5\n"
    else:
        content = f"ticket_id,{long_field},priority,status,hours\n111111111,Acme,low,new,1.5\n"

    response = await client.post(
        "/tickets/import",
        files={"file": ("long.csv", content.encode("utf-8"), "text/csv")},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422
    assert response.json() == {
        "detail": "Request validation failed",
        "errors": [
            {
                "field": "file",
                "location": "file",
                "message": "File is not a readable CSV: a field is longer than 131072 characters",
            }
        ],
    }


async def test_oversized_file_fails_413(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    oversized = HEADER.encode("utf-8") + b"1" * (5 * 1024 * 1024 + 1)

    response = await client.post(
        "/tickets/import",
        files={"file": ("huge.csv", oversized, "text/csv")},
        headers=auth_headers(admin),
    )

    assert response.status_code == 413


async def test_an_oversized_request_body_is_refused_before_it_is_read(client: AsyncClient) -> None:
    # No token at all: the size cap runs before authentication and before
    # the multipart parser, so the server never receives the body.
    response = await client.post(
        "/tickets/import",
        content=b"x" * (6 * 1024 * 1024),
        headers={"Content-Type": "multipart/form-data; boundary=x"},
    )

    assert response.status_code == 413
    assert response.json() == {"detail": "File exceeds the 5 MB limit"}


async def test_the_size_cap_still_applies_when_the_app_is_served_under_a_path_prefix() -> None:
    # Behind `uvicorn --root-path /api` the ASGI path carries the prefix.
    # An exact match on "/tickets/import" would silently disable the cap.
    transport = ASGITransport(app=app, root_path="/api")
    async with AsyncClient(transport=transport, base_url="http://test") as prefixed:
        response = await prefixed.post(
            "/api/tickets/import",
            content=b"x" * (6 * 1024 * 1024),
            headers={"Content-Type": "multipart/form-data; boundary=x"},
        )

    assert response.status_code == 413
    assert response.json() == {"detail": "File exceeds the 5 MB limit"}


async def test_an_oversized_body_without_a_declared_length_is_cut_off(client: AsyncClient) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        # Well-formed multipart framing, so the parser keeps reading the
        # file part instead of rejecting the body as malformed early.
        yield b'--x\r\nContent-Disposition: form-data; name="file"; filename="big.csv"\r\nContent-Type: text/csv\r\n\r\n'
        for _ in range(7):
            yield b"1" * (1024 * 1024)

    # A streamed body has no Content-Length, so only counting the bytes as
    # they arrive can enforce the cap.
    response = await client.post(
        "/tickets/import", content=chunks(), headers={"Content-Type": "multipart/form-data; boundary=x"}
    )

    assert response.status_code == 413
    assert response.json() == {"detail": "File exceeds the 5 MB limit"}


async def test_a_header_with_a_repeated_column_is_rejected(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    # The set of names matches the required columns, but "hours" appears
    # twice, so every row would silently use only the last hours value.
    admin = await make_user(username="admin1", role=Role.ADMIN)
    content = b"ticket_id,customer,priority,status,hours,hours\n111111111,Acme,low,new,1.5,2.0\n"

    response = await client.post(
        "/tickets/import", files={"file": ("dup.csv", content, "text/csv")}, headers=auth_headers(admin)
    )

    assert response.status_code == 422
    assert response.json() == {
        "detail": "Request validation failed",
        "errors": [
            {
                "field": "file",
                "location": "file",
                "message": "CSV header must be exactly: customer, hours, priority, status, ticket_id",
            }
        ],
    }


async def test_partial_success_reports_errors_and_only_inserts_valid_rows(
    client: AsyncClient,
    db_session: AsyncSession,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    # Pre-existing ticket in the DB that the import file will conflict with.
    create_response = await client.post(
        "/tickets",
        json={"ticket_id": "999999999", "customer": "Existing", "priority": "low", "hours": 1.0},
        headers=auth_headers(admin),
    )
    assert create_response.status_code == 201

    response = await client.post(
        "/tickets/import",
        files=_csv_file(
            "111111111,Acme,low,new,1.5",
            "999999999,Acme,low,new,2.0",  # conflicts with the pre-existing ticket
            "bad-id,Acme,low,new,1.0",  # invalid ticket_id
        ),
        headers=auth_headers(admin),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert body["inserted"] == 1
    assert body["skipped"] == 2
    reasons_by_row = {e["row_number"]: e["reason"] for e in body["errors"]}
    assert "already exists" in reasons_by_row[3]
    assert reasons_by_row[4] == "ticket_id: must be exactly 9 digits"


# --- Lifecycle and modes ---


async def _import(client: AsyncClient, headers: dict[str, str], *rows: str, mode: str | None = None) -> dict[str, Any]:
    params = {"mode": mode} if mode else {}
    response = await client.post("/tickets/import", files=_csv_file(*rows), params=params, headers=headers)
    assert response.status_code == 200, response.json()
    return dict(response.json())


async def _existing_ticket(client: AsyncClient, headers: dict[str, str], agent: User, *statuses: str) -> dict[str, Any]:
    """Ticket 999999999, assigned to agent and walked through statuses."""
    response = await client.post(
        "/tickets",
        json={
            "ticket_id": "999999999",
            "customer": "Existing",
            "priority": "low",
            "hours": 1.0,
            "assigned_agent_id": agent.id,
        },
        headers=headers,
    )
    assert response.status_code == 201
    ticket = dict(response.json())
    for status in statuses:
        response = await client.patch(f"/tickets/{ticket['id']}", json={"status": status}, headers=headers)
        assert response.status_code == 200, response.json()
        ticket = dict(response.json())
    return ticket


async def test_a_new_row_must_start_as_new(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    body = await _import(client, auth_headers(admin), "111111111,Acme,low,closed,1.5", mode="update")

    assert body["inserted"] == 0
    assert body["errors"] == [
        {"row_number": 2, "ticket_id": "111111111", "reason": "a new ticket must start as new, not closed"}
    ]


async def test_create_mode_never_touches_an_existing_ticket(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    """Acceptance criterion 3: the existing ticket keeps its values."""
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(admin)
    existing = await _existing_ticket(client, headers, agent, "open")

    body = await _import(client, headers, "999999999,Other Co,high,in_progress,2.0")

    assert body["updated"] == 0
    assert body["errors"][0]["reason"] == "duplicate ticket_id: already exists (use mode=update to change it)"
    stored = (await client.get(f"/tickets/{existing['id']}", headers=headers)).json()
    assert (stored["customer"], stored["status"]) == ("Existing", "open")


async def test_update_mode_overwrites_fields_and_advances_status(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(admin)
    existing = await _existing_ticket(client, headers, agent, "open")

    body = await _import(client, headers, "999999999,Other Co,high,in_progress,2.0", mode="update")

    assert (body["inserted"], body["updated"], body["skipped"]) == (0, 1, 0)
    stored = (await client.get(f"/tickets/{existing['id']}", headers=headers)).json()
    assert (stored["customer"], stored["priority"], stored["status"], stored["hours"]) == (
        "Other Co",
        "high",
        "in_progress",
        "2.0",
    )
    assert stored["assigned_agent_id"] == agent.id  # not a CSV column, so kept


async def test_update_mode_skips_a_disallowed_move_with_the_reason(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(admin)
    existing = await _existing_ticket(client, headers, agent)

    body = await _import(client, headers, "999999999,Other Co,high,resolved,2.0", mode="update")

    assert body["errors"] == [
        {"row_number": 2, "ticket_id": "999999999", "reason": "Status cannot change from new to resolved"}
    ]
    stored = (await client.get(f"/tickets/{existing['id']}", headers=headers)).json()
    assert stored["customer"] == "Existing"


async def test_update_mode_cannot_close_a_resolved_ticket(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    """Closing needs an accept decision, which a CSV row cannot record."""
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(admin)
    await _existing_ticket(client, headers, agent, "open", "in_progress", "resolved")

    body = await _import(client, headers, "999999999,Existing,low,closed,1.0", mode="update")

    assert "accepted or rejected" in body["errors"][0]["reason"]


async def test_update_mode_skips_a_closed_ticket(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(admin)
    existing = await _existing_ticket(client, headers, agent, "open", "in_progress", "resolved")
    accept = await client.post(f"/tickets/{existing['id']}/resolution", json={"decision": "accepted"}, headers=headers)
    assert accept.status_code == 200

    body = await _import(client, headers, "999999999,Other Co,low,closed,1.0", mode="update")

    assert body["errors"][0]["reason"] == "Ticket is closed and cannot be edited"


async def test_a_repeated_ticket_id_uses_the_first_row_and_names_it(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    body = await _import(
        client,
        auth_headers(admin),
        "111111111,Acme,low,new,1.5",
        "111111111,Acme,low,open,1.5",
        "111111111,Acme,low,in_progress,1.5",
    )

    assert body["inserted"] == 1
    assert [(e["row_number"], e["reason"]) for e in body["errors"]] == [
        (3, "duplicate ticket_id: already used on row 2"),
        (4, "duplicate ticket_id: already used on row 2"),
    ]


async def test_a_skipped_row_does_not_claim_its_ticket_id(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    body = await _import(client, auth_headers(admin), "111111111,Acme,low,closed,1.5", "111111111,Acme,low,new,1.5")

    assert body["inserted"] == 1
    assert [e["row_number"] for e in body["errors"]] == [2]


async def test_an_unknown_mode_fails_422(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/tickets/import",
        files=_csv_file("111111111,Acme,low,new,1.5"),
        params={"mode": "merge"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422
    assert response.json()["errors"][0]["field"] == "mode"


async def test_an_import_that_keeps_meeting_concurrent_inserts_answers_409_and_imports_nothing(
    client: AsyncClient,
    db_session: AsyncSession,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Each attempt meets a ticket_id that "another request" inserted just
    # after the existence check (a row added to the same transaction, which
    # the retry's rollback removes again). The admin must learn that
    # nothing was written and that a retry is safe, not get a 500.
    admin = await make_user(username="admin1", role=Role.ADMIN)
    await db_session.commit()
    real_apply_rows = ticket_import_service._apply_rows

    async def apply_rows_then_clash(session: AsyncSession, *args: Any) -> Any:
        result = await real_apply_rows(session, *args)
        session.add(
            Ticket(ticket_id="111111111", customer="Other", priority=Priority.LOW, status=Status.NEW, hours=Decimal(1))
        )
        return result

    monkeypatch.setattr(ticket_import_service, "_apply_rows", apply_rows_then_clash)

    response = await client.post(
        "/tickets/import",
        files=_csv_file("111111111,Acme,low,new,1.5", "222222222,Globex,high,new,4.0"),
        headers=auth_headers(admin),
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Other requests created tickets from this file during the import. Nothing was imported, so retry it.",
        "errors": [],
    }
    assert (await db_session.scalars(select(Ticket.ticket_id))).all() == []
