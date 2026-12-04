from collections.abc import Awaitable, Callable
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models import ResolutionDecision, Role, TicketResolution, User

VALID_PAYLOAD = {"ticket_id": "123456789", "customer": "Acme", "priority": "low", "hours": 1.5}


async def _create_assigned(client: AsyncClient, agent: User, headers: dict[str, str]) -> dict[str, Any]:
    response = await client.post("/tickets", json={**VALID_PAYLOAD, "assigned_agent_id": agent.id}, headers=headers)
    assert response.status_code == 201
    return dict(response.json())


async def _walk(client: AsyncClient, ticket_id: int, headers: dict[str, str], *statuses: str) -> dict[str, Any]:
    """PATCHes the ticket through each status in turn, failing loudly if a
    step the test relies on is refused."""
    body: dict[str, Any] = {}
    for status in statuses:
        response = await client.patch(f"/tickets/{ticket_id}", json={"status": status}, headers=headers)
        assert response.status_code == 200, response.json()
        body = response.json()
    return body


async def _close(client: AsyncClient, ticket_id: int, headers: dict[str, str]) -> None:
    await _walk(client, ticket_id, headers, "open", "in_progress", "resolved")
    response = await client.post(f"/tickets/{ticket_id}/resolution", json={"decision": "accepted"}, headers=headers)
    assert response.status_code == 200, response.json()


async def test_agent_can_create_an_unassigned_ticket(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.post("/tickets", json=VALID_PAYLOAD, headers=auth_headers(agent))

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "new"
    assert body["assigned_agent_id"] is None


async def test_create_with_any_status_but_new_fails_422(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.post("/tickets", json={**VALID_PAYLOAD, "status": "open"}, headers=auth_headers(agent))

    assert response.status_code == 422
    assert response.json()["errors"] == [
        {"field": "status", "location": "body", "message": "a new ticket must start as new"}
    ]


async def test_agent_can_create_a_ticket_assigned_to_self(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.post(
        "/tickets", json={**VALID_PAYLOAD, "assigned_agent_id": agent.id}, headers=auth_headers(agent)
    )

    assert response.status_code == 201
    assert response.json()["assigned_agent_id"] == agent.id


async def test_agent_cannot_create_a_ticket_assigned_to_another_agent(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    other = await make_user(username="agent2", role=Role.AGENT)

    response = await client.post(
        "/tickets", json={**VALID_PAYLOAD, "assigned_agent_id": other.id}, headers=auth_headers(agent)
    )

    assert response.status_code == 403


async def test_admin_can_create_a_ticket_assigned_to_any_agent(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.post(
        "/tickets", json={**VALID_PAYLOAD, "assigned_agent_id": agent.id}, headers=auth_headers(admin)
    )

    assert response.status_code == 201
    assert response.json()["assigned_agent_id"] == agent.id


async def test_duplicate_ticket_id_fails_409(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    existing = (await client.post("/tickets", json=VALID_PAYLOAD, headers=headers)).json()

    response = await client.post("/tickets", json=VALID_PAYLOAD, headers=headers)

    assert response.status_code == 409
    assert response.json() == {
        "detail": "ticket_id already exists",
        "errors": [{"field": "ticket_id", "value": "123456789", "existing_id": existing["id"]}],
    }


async def test_invalid_ticket_id_format_fails_422(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.post("/tickets", json={**VALID_PAYLOAD, "ticket_id": "12345"}, headers=auth_headers(agent))

    assert response.status_code == 422


async def test_hours_out_of_step_fails_422(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.post("/tickets", json={**VALID_PAYLOAD, "hours": 1.3}, headers=auth_headers(agent))

    assert response.status_code == 422


async def test_get_ticket_by_id(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    created = (await client.post("/tickets", json=VALID_PAYLOAD, headers=headers)).json()

    response = await client.get(f"/tickets/{created['id']}", headers=headers)

    assert response.status_code == 200
    assert response.json()["ticket_id"] == "123456789"


async def test_get_nonexistent_ticket_returns_404(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.get("/tickets/999999", headers=auth_headers(agent))

    assert response.status_code == 404


async def test_assigned_agent_can_update_their_own_ticket(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    created = (
        await client.post("/tickets", json={**VALID_PAYLOAD, "assigned_agent_id": agent.id}, headers=headers)
    ).json()

    response = await client.patch(f"/tickets/{created['id']}", json={"status": "open"}, headers=headers)

    assert response.status_code == 200
    assert response.json()["status"] == "open"


async def test_agent_cannot_update_a_ticket_assigned_to_someone_else(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    owner = await make_user(username="agent1", role=Role.AGENT)
    other = await make_user(username="agent2", role=Role.AGENT)
    created = (
        await client.post(
            "/tickets", json={**VALID_PAYLOAD, "assigned_agent_id": owner.id}, headers=auth_headers(owner)
        )
    ).json()

    response = await client.patch(
        f"/tickets/{created['id']}", json={"status": "in_progress"}, headers=auth_headers(other)
    )

    assert response.status_code == 403


async def test_agent_cannot_update_an_unassigned_ticket(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    admin = await make_user(username="admin1", role=Role.ADMIN)
    created = (await client.post("/tickets", json=VALID_PAYLOAD, headers=auth_headers(admin))).json()

    response = await client.patch(
        f"/tickets/{created['id']}", json={"status": "in_progress"}, headers=auth_headers(agent)
    )

    assert response.status_code == 403


async def test_agent_cannot_reassign_even_their_own_ticket(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    other = await make_user(username="agent2", role=Role.AGENT)
    headers = auth_headers(agent)
    created = (
        await client.post("/tickets", json={**VALID_PAYLOAD, "assigned_agent_id": agent.id}, headers=headers)
    ).json()

    response = await client.patch(f"/tickets/{created['id']}", json={"assigned_agent_id": other.id}, headers=headers)

    assert response.status_code == 403


async def test_admin_can_reassign_a_ticket(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent1 = await make_user(username="agent1", role=Role.AGENT)
    agent2 = await make_user(username="agent2", role=Role.AGENT)
    created = (
        await client.post(
            "/tickets", json={**VALID_PAYLOAD, "assigned_agent_id": agent1.id}, headers=auth_headers(admin)
        )
    ).json()

    response = await client.patch(
        f"/tickets/{created['id']}", json={"assigned_agent_id": agent2.id}, headers=auth_headers(admin)
    )

    assert response.status_code == 200
    assert response.json()["assigned_agent_id"] == agent2.id


async def test_closed_ticket_cannot_be_patched_even_by_an_admin(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)
    created = await _create_assigned(client, agent, auth_headers(admin))
    await _close(client, created["id"], auth_headers(admin))

    response = await client.patch(
        f"/tickets/{created['id']}", json={"customer": "New Name"}, headers=auth_headers(admin)
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Ticket is closed and cannot be edited",
        "errors": [{"field": "status", "value": "closed", "existing_id": created["id"]}],
    }


async def test_update_nonexistent_ticket_returns_404(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.patch("/tickets/999999", json={"customer": "New Name"}, headers=auth_headers(admin))

    assert response.status_code == 404


# --- Lifecycle (requirements.md, "Ticket lifecycle") ---


async def test_a_ticket_can_walk_the_whole_lifecycle_and_close(
    client: AsyncClient,
    db_session: AsyncSession,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    created = await _create_assigned(client, agent, headers)

    # The three working statuses may come in any order, and repeat.
    await _walk(client, created["id"], headers, "open", "on_hold", "in_progress", "awaiting_customer", "on_hold")
    await _walk(client, created["id"], headers, "resolved")
    response = await client.post(f"/tickets/{created['id']}/resolution", json={"decision": "accepted"}, headers=headers)

    assert response.status_code == 200
    assert response.json()["status"] == "closed"
    decisions = (await db_session.execute(select(TicketResolution))).scalars().all()
    assert [(d.decision, d.decided_by_id) for d in decisions] == [(ResolutionDecision.ACCEPTED, agent.id)]


async def test_skipping_a_step_fails_409_and_changes_nothing(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    created = await _create_assigned(client, agent, headers)

    response = await client.patch(
        f"/tickets/{created['id']}", json={"status": "in_progress", "customer": "Changed"}, headers=headers
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Status cannot change from new to in_progress",
        "errors": [{"field": "status", "value": "new", "existing_id": created["id"]}],
    }
    unchanged = (await client.get(f"/tickets/{created['id']}", headers=headers)).json()
    assert (unchanged["status"], unchanged["customer"]) == ("new", "Acme")


async def test_going_back_to_open_fails_409(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    created = await _create_assigned(client, agent, headers)
    await _walk(client, created["id"], headers, "open", "in_progress")

    response = await client.patch(f"/tickets/{created['id']}", json={"status": "open"}, headers=headers)

    assert response.status_code == 409


async def test_resending_the_current_status_is_allowed(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    created = await _create_assigned(client, agent, headers)
    await _walk(client, created["id"], headers, "open")

    response = await client.patch(f"/tickets/{created['id']}", json={"status": "open", "hours": 3.0}, headers=headers)

    assert response.status_code == 200
    assert response.json()["hours"] == "3.0"


async def test_opening_an_unassigned_ticket_fails_409(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    created = (await client.post("/tickets", json=VALID_PAYLOAD, headers=auth_headers(admin))).json()

    response = await client.patch(f"/tickets/{created['id']}", json={"status": "open"}, headers=auth_headers(admin))

    assert response.status_code == 409
    assert response.json() == {
        "detail": "A ticket must have an assigned agent to be open",
        "errors": [{"field": "assigned_agent_id", "value": "null", "existing_id": created["id"]}],
    }


async def test_admin_can_assign_and_open_in_one_request(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)
    created = (await client.post("/tickets", json=VALID_PAYLOAD, headers=auth_headers(admin))).json()

    response = await client.patch(
        f"/tickets/{created['id']}", json={"status": "open", "assigned_agent_id": agent.id}, headers=auth_headers(admin)
    )

    assert response.status_code == 200
    assert (response.json()["status"], response.json()["assigned_agent_id"]) == ("open", agent.id)


async def test_unassigning_a_ticket_past_new_fails_409(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)
    created = await _create_assigned(client, agent, auth_headers(admin))
    await _walk(client, created["id"], auth_headers(admin), "open")

    response = await client.patch(
        f"/tickets/{created['id']}", json={"assigned_agent_id": None}, headers=auth_headers(admin)
    )

    assert response.status_code == 409


async def test_a_resolved_ticket_cannot_be_closed_by_patch(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    created = await _create_assigned(client, agent, headers)
    await _walk(client, created["id"], headers, "open", "in_progress", "resolved")

    response = await client.patch(f"/tickets/{created['id']}", json={"status": "closed"}, headers=headers)

    assert response.status_code == 409
    assert "accepted or rejected" in response.json()["detail"]


async def test_rejecting_requires_a_note_422(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    created = await _create_assigned(client, agent, headers)
    await _walk(client, created["id"], headers, "open", "in_progress", "resolved")

    response = await client.post(f"/tickets/{created['id']}/resolution", json={"decision": "rejected"}, headers=headers)

    assert response.status_code == 422
    assert response.json()["errors"][0]["field"] == "note"


async def test_rejecting_with_a_note_resumes_work_and_keeps_the_note(
    client: AsyncClient,
    db_session: AsyncSession,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    created = await _create_assigned(client, agent, headers)
    await _walk(client, created["id"], headers, "open", "in_progress", "resolved")

    response = await client.post(
        f"/tickets/{created['id']}/resolution",
        json={"decision": "rejected", "note": "Customer says the export still fails"},
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["status"] == "in_progress"
    decision = (await db_session.execute(select(TicketResolution))).scalar_one()
    assert (decision.decision, decision.note) == (ResolutionDecision.REJECTED, "Customer says the export still fails")


async def test_a_decision_on_an_unresolved_ticket_fails_409(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    headers = auth_headers(agent)
    created = await _create_assigned(client, agent, headers)

    response = await client.post(f"/tickets/{created['id']}/resolution", json={"decision": "accepted"}, headers=headers)

    assert response.status_code == 409
    assert response.json()["detail"] == "Only a resolved ticket can be accepted or rejected"


async def test_agent_cannot_decide_on_another_agents_ticket(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    owner = await make_user(username="agent1", role=Role.AGENT)
    other = await make_user(username="agent2", role=Role.AGENT)
    created = await _create_assigned(client, owner, auth_headers(owner))
    await _walk(client, created["id"], auth_headers(owner), "open", "in_progress", "resolved")

    response = await client.post(
        f"/tickets/{created['id']}/resolution", json={"decision": "accepted"}, headers=auth_headers(other)
    )

    assert response.status_code == 403


async def test_reassigning_to_anyone_but_an_active_agent_fails_422_and_changes_nothing(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)
    inactive = await make_user(username="gone", role=Role.AGENT, is_active=False)
    created = (
        await client.post(
            "/tickets", json={**VALID_PAYLOAD, "assigned_agent_id": agent.id}, headers=auth_headers(admin)
        )
    ).json()

    for target in (inactive.id, admin.id, 2_000_000_000):
        response = await client.patch(
            f"/tickets/{created['id']}",
            json={"assigned_agent_id": target, "customer": "Changed"},
            headers=auth_headers(admin),
        )

        assert response.status_code == 422
        assert response.json() == {
            "detail": "Request validation failed",
            "errors": [
                {
                    "field": "assigned_agent_id",
                    "location": "body",
                    "message": f"assigned_agent_id {target} does not reference an active agent",
                }
            ],
        }

    stored = (await client.get(f"/tickets/{created['id']}", headers=auth_headers(admin))).json()
    assert (stored["assigned_agent_id"], stored["customer"]) == (agent.id, "Acme")


async def test_patch_changes_customer_and_priority_and_leaves_omitted_fields_alone(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], auth_headers: Callable[[User], dict[str, str]]
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    created = (await client.post("/tickets", json=VALID_PAYLOAD, headers=auth_headers(admin))).json()

    response = await client.patch(
        f"/tickets/{created['id']}", json={"customer": "Globex", "priority": "high"}, headers=auth_headers(admin)
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["customer"], body["priority"]) == ("Globex", "high")
    assert (body["status"], body["hours"], body["ticket_id"]) == ("new", created["hours"], "123456789")
    stored = (await client.get(f"/tickets/{created['id']}", headers=auth_headers(admin))).json()
    assert (stored["customer"], stored["priority"]) == ("Globex", "high")
