"""Admin actions that are each allowed on their own but leave the system in
a state nobody can recover from through the API.

There is no public signup and no other way to create an admin, so losing
the last active admin locks every user-management endpoint for good.
"""

from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient

from src.models import Role, User


@pytest.mark.parametrize("change", [{"is_active": False}, {"role": "agent"}])
async def test_the_last_active_admin_cannot_remove_their_own_admin_access(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    change: dict[str, object],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.patch(f"/users/{admin.id}", json=change, headers=auth_headers(admin))

    assert response.status_code == 409
    assert response.json()["detail"] == "At least one active admin must remain"
    # Nothing changed, so the admin still works.
    assert (await client.get("/users", headers=auth_headers(admin))).status_code == 200


async def test_an_inactive_admin_does_not_count_toward_the_last_admin(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    await make_user(username="admin2", role=Role.ADMIN, is_active=False)

    response = await client.patch(f"/users/{admin.id}", json={"is_active": False}, headers=auth_headers(admin))

    assert response.status_code == 409


async def test_an_admin_can_step_down_while_another_active_admin_remains(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    await make_user(username="admin2", role=Role.ADMIN)

    response = await client.patch(f"/users/{admin.id}", json={"role": "agent"}, headers=auth_headers(admin))

    assert response.status_code == 200
    assert response.json()["role"] == "agent"


async def test_a_new_ticket_cannot_be_assigned_to_a_deactivated_agent(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    # FR21 keeps a deactivated agent's existing tickets where they are, but
    # handing them new work would create tickets nobody can edit.
    admin = await make_user(username="admin1", role=Role.ADMIN)
    gone = await make_user(username="gone", is_active=False)

    response = await client.post(
        "/tickets",
        json={
            "ticket_id": "123456789",
            "customer": "Acme",
            "priority": "low",
            "hours": "1.0",
            "assigned_agent_id": gone.id,
        },
        headers=auth_headers(admin),
    )

    assert response.status_code == 422
    assert response.json()["errors"][0]["field"] == "assigned_agent_id"
