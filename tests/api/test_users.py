from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient

from src.models import Role, User


async def test_admin_can_create_a_user(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/users",
        json={
            "username": "new_agent",
            "email": "new_agent@example.com",
            "password": "a-real-password",
            "role": "agent",
        },
        headers=auth_headers(admin),
    )

    assert response.status_code == 201
    body = response.json()
    assert body["username"] == "new_agent"
    assert body["email"] == "new_agent@example.com"
    assert body["role"] == "agent"
    assert body["is_active"] is True
    assert "password" not in body
    assert "password_hash" not in body


async def test_create_user_fails_on_duplicate_username(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    await make_user(username="taken")

    response = await client.post(
        "/users",
        json={"username": "taken", "email": "different@example.com", "password": "a-real-password", "role": "agent"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 409
    # Names the field but never identifies the existing account.
    assert response.json() == {
        "detail": "username already exists",
        "errors": [{"field": "username", "value": "taken"}],
    }


async def test_agent_cannot_create_a_user(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.post(
        "/users",
        json={
            "username": "new_agent",
            "email": "new_agent@example.com",
            "password": "a-real-password",
            "role": "agent",
        },
        headers=auth_headers(agent),
    )

    assert response.status_code == 403


async def test_unauthenticated_request_cannot_create_a_user(client: AsyncClient) -> None:
    response = await client.post(
        "/users",
        json={
            "username": "new_agent",
            "email": "new_agent@example.com",
            "password": "a-real-password",
            "role": "agent",
        },
    )

    assert response.status_code == 401


async def test_admin_can_list_all_users_including_deactivated(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    await make_user(username="agent1", role=Role.AGENT)
    await make_user(username="gone", role=Role.AGENT, is_active=False)

    response = await client.get("/users", headers=auth_headers(admin))

    assert response.status_code == 200
    body = response.json()
    assert [u["username"] for u in body] == ["admin1", "agent1", "gone"]
    assert body[2]["is_active"] is False
    assert all("password" not in u and "password_hash" not in u for u in body)


async def test_agent_cannot_list_users(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.get("/users", headers=auth_headers(agent))

    assert response.status_code == 403


async def test_unauthenticated_request_cannot_list_users(client: AsyncClient) -> None:
    response = await client.get("/users")

    assert response.status_code == 401


async def test_admin_can_deactivate_a_user(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT, is_active=True)

    response = await client.patch(f"/users/{agent.id}", json={"is_active": False}, headers=auth_headers(admin))

    assert response.status_code == 200
    assert response.json()["is_active"] is False


async def test_update_a_nonexistent_user_returns_404(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.patch("/users/999999", json={"is_active": False}, headers=auth_headers(admin))

    assert response.status_code == 404


async def test_agent_cannot_update_a_user(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT)
    other = await make_user(username="agent2", role=Role.AGENT)

    response = await client.patch(f"/users/{other.id}", json={"is_active": False}, headers=auth_headers(agent))

    assert response.status_code == 403


async def test_there_is_no_delete_users_endpoint(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", role=Role.AGENT)

    response = await client.delete(f"/users/{agent.id}", headers=auth_headers(admin))

    assert response.status_code == 405


async def test_create_user_requires_an_email(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/users",
        json={"username": "new_agent", "password": "a-real-password", "role": "agent"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422


@pytest.mark.parametrize(
    "bad_email", ["not-an-email", "two@@example.com", "no-domain@", "a@localhost", "a b@example.com"]
)
async def test_create_user_rejects_a_malformed_email(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    bad_email: str,
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    response = await client.post(
        "/users",
        json={"username": "new_agent", "email": bad_email, "password": "a-real-password", "role": "agent"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 422


async def test_create_user_stores_the_email_lowercased_and_rejects_a_case_variant_duplicate(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)

    first = await client.post(
        "/users",
        json={"username": "alice", "email": " Alice@Example.COM ", "password": "a-real-password", "role": "agent"},
        headers=auth_headers(admin),
    )
    second = await client.post(
        "/users",
        json={"username": "alice2", "email": "alice@example.com", "password": "a-real-password", "role": "agent"},
        headers=auth_headers(admin),
    )

    assert first.status_code == 201
    assert first.json()["email"] == "alice@example.com"
    assert second.status_code == 409
    assert second.json()["errors"] == [{"field": "email", "value": "alice@example.com"}]


async def test_admin_can_change_a_users_email_but_not_to_one_already_in_use(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1")

    changed = await client.patch(
        f"/users/{agent.id}", json={"email": "agent1@new.example.com"}, headers=auth_headers(admin)
    )
    clash = await client.patch(f"/users/{agent.id}", json={"email": "admin1@example.com"}, headers=auth_headers(admin))

    assert changed.status_code == 200
    assert changed.json()["email"] == "agent1@new.example.com"
    assert clash.status_code == 409
    assert clash.json() == {
        "detail": "email already exists",
        "errors": [{"field": "email", "value": "admin1@example.com"}],
    }


async def test_admin_setting_a_password_logs_that_user_out_everywhere(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", password="old-password")
    agents_old_headers = auth_headers(agent)

    response = await client.patch(
        f"/users/{agent.id}", json={"password": "admin-set-password"}, headers=auth_headers(admin)
    )

    assert response.status_code == 200
    assert (await client.get("/tickets", headers=agents_old_headers)).status_code == 401
