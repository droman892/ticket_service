"""CPU-bound work inside an async handler.

bcrypt is deliberately slow (about half a second at the cost factor used
here). Called directly from an `async def` route, it runs on the event loop
thread, and every other request the process is serving stalls until it
finishes, including ones that need no hashing at all. Ten concurrent logins
would freeze the whole API for several seconds.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient

from src.core import security
from src.models import User


async def _longest_stall(client: AsyncClient, until: asyncio.Task[object]) -> float:
    """Sends cheap requests back to back until `until` finishes and returns
    the longest gap between two of them completing."""
    longest = 0.0
    last = time.perf_counter()
    while not until.done():
        await client.get("/openapi.json")
        # An in-process request to a cached route does no real I/O, so it
        # can finish without ever yielding to the event loop. Without this
        # the loop would starve the very request it is measuring.
        await asyncio.sleep(0.01)
        now = time.perf_counter()
        longest = max(longest, now - last)
        last = now
    return longest


async def test_a_login_does_not_block_other_requests_while_it_hashes(
    live_client: AsyncClient,
    make_committed_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A higher cost than production, so one hash (~0.6 s) is far longer
    # than any normal gap between cheap requests. The rest of the suite
    # uses a low cost factor for speed (tests/conftest.py).
    monkeypatch.setattr(security, "BCRYPT_ROUNDS", 13)
    await make_committed_user(username="agent1", password="password123")
    await live_client.get("/openapi.json")  # build the cached schema first

    login = asyncio.create_task(
        live_client.post("/auth/login", json={"username": "agent1", "password": "password123"})
    )
    stall = await _longest_stall(live_client, login)

    assert (await login).status_code == 200
    assert stall < 0.25, f"other requests stalled for {stall:.2f}s while a login hashed its password"
