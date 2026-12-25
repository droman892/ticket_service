from collections.abc import Awaitable, Callable

from httpx import AsyncClient

from src.models import Role, User


async def test_an_agent_sees_every_agent_by_name_and_no_addresses(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    zoe = await make_user(username="zoe", role=Role.AGENT)
    adam = await make_user(username="adam", role=Role.AGENT, is_active=False)
    await make_user(username="boss", role=Role.ADMIN)

    response = await client.get("/agents", headers=auth_headers(zoe))

    assert response.status_code == 200
    # Exact, so a field added to the model can't leak through unnoticed.
    assert response.json() == [
        {"id": adam.id, "username": "adam", "is_active": False},
        {"id": zoe.id, "username": "zoe", "is_active": True},
    ]


async def test_an_admin_can_list_agents(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="boss", role=Role.ADMIN)

    response = await client.get("/agents", headers=auth_headers(admin))

    assert response.status_code == 200
    assert response.json() == []


async def test_listing_agents_needs_a_login(client: AsyncClient) -> None:
    assert (await client.get("/agents")).status_code == 401


async def test_the_user_list_is_still_admin_only(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="zoe", role=Role.AGENT)

    assert (await client.get("/users", headers=auth_headers(agent))).status_code == 403
