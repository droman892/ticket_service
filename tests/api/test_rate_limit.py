"""Rate limits on the routes an anonymous client can use to guess
credentials or send email, and on the CSV import (FR28).

Each test installs its own small limits on a fake clock, so a window can
end without the test sleeping. The autouse fixture in tests/conftest.py
puts fresh default limits back before the next test.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from src.api import auth as auth_api
from src.api.rate_limit import TOO_MANY_REQUESTS_DETAIL, RateLimits, address_key
from src.config import Settings, get_settings
from src.main import app
from src.models import Role, User
from src.services.auth_service import AuthenticationError
from tests.conftest import SentEmail

LIMITED_BODY = {"detail": TOO_MANY_REQUESTS_DETAIL}
# Large enough that only the limit a test is about can trip.
GENEROUS = "1000/1m"


class FakeClock:
    def __init__(self) -> None:
        self.now = 5000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def _install(clock: FakeClock, **limits: str) -> None:
    """Replace the app's limiters with ones built from these settings, every
    other limit generous."""
    names = [
        "rate_limit_login_ip",
        "rate_limit_login_global",
        "rate_limit_login_username",
        "rate_limit_reset_request_ip",
        "rate_limit_reset_request_email",
        "rate_limit_reset_confirm_ip",
        "rate_limit_import_user",
        "rate_limit_change_password_user",
    ]
    update = {name: limits.get(name, GENEROUS) for name in names}
    settings = get_settings().model_copy(update=update)
    app.state.rate_limits = RateLimits.from_settings(settings, clock=clock)


@asynccontextmanager
async def _client_from(ip: str) -> AsyncIterator[AsyncClient]:
    """A client whose connection comes from this address. The `client`
    fixture's dependency overrides (database session, outbox) apply to it
    too, because they are set on the app."""
    transport = ASGITransport(app=app, client=(ip, 51000))
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


def _assert_limited(response: Response, retry_after: int) -> None:
    assert response.status_code == 429
    assert response.json() == LIMITED_BODY
    assert response.headers["retry-after"] == str(retry_after)


async def _login(client: AsyncClient, username: str, password: str = "wrong-password") -> Response:
    return await client.post("/auth/login", json={"username": username, "password": password})


# --- Login -------------------------------------------------------------------


async def test_login_is_refused_with_429_and_retry_after_once_an_ip_reaches_its_limit(
    client: AsyncClient, clock: FakeClock
) -> None:
    _install(clock, rate_limit_login_ip="3/1m")

    statuses = [(await _login(client, f"user{i}")).status_code for i in range(3)]
    limited = await _login(client, "user3")

    assert statuses == [401, 401, 401]
    _assert_limited(limited, 60)


async def test_the_login_limit_resets_when_the_window_ends(client: AsyncClient, clock: FakeClock) -> None:
    _install(clock, rate_limit_login_ip="2/1m")
    await _login(client, "a")
    await _login(client, "b")
    clock.advance(45)
    _assert_limited(await _login(client, "c"), 15)

    clock.advance(15)

    assert (await _login(client, "d")).status_code == 401


async def test_the_per_username_limit_holds_when_every_attempt_comes_from_a_new_ip(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], clock: FakeClock
) -> None:
    await make_user(username="agent1", password="correct-password")
    _install(clock, rate_limit_login_username="3/15m")

    statuses = []
    for i in range(4):
        async with _client_from(f"198.51.100.{i + 1}") as other:
            statuses.append((await _login(other, "agent1")).status_code)

    assert statuses == [401, 401, 401, 429]


async def test_the_per_username_limit_treats_existing_and_unknown_usernames_the_same(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], clock: FakeClock
) -> None:
    await make_user(username="agent1", password="correct-password")
    _install(clock, rate_limit_login_username="2/15m")

    existing = [await _login(client, "agent1") for _ in range(3)]
    unknown = [await _login(client, "ghost") for _ in range(3)]

    assert [r.status_code for r in existing] == [401, 401, 429]
    assert [r.status_code for r in unknown] == [401, 401, 429]
    assert existing[2].json() == unknown[2].json()
    assert existing[2].headers["retry-after"] == unknown[2].headers["retry-after"] == "900"

    clock.advance(900)

    assert (await _login(client, "agent1")).status_code == 401
    assert (await _login(client, "ghost")).status_code == 401


async def test_a_limited_login_is_refused_even_with_the_correct_password(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], clock: FakeClock
) -> None:
    await make_user(username="agent1", password="correct-password")
    _install(clock, rate_limit_login_username="2/15m")
    await _login(client, "agent1")
    await _login(client, "agent1")

    response = await _login(client, "agent1", "correct-password")

    _assert_limited(response, 900)


async def test_a_limited_login_never_reaches_the_password_check(
    client: AsyncClient, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(clock, rate_limit_login_ip="1/1m")
    await _login(client, "first")
    calls: list[str] = []

    async def spy(*args: Any) -> None:
        calls.append("authenticate")
        raise AssertionError("authenticate ran for a limited request")

    monkeypatch.setattr(auth_api, "authenticate", spy)

    response = await _login(client, "second")

    assert response.status_code == 429
    assert calls == []


async def test_the_429_never_echoes_the_submitted_username(client: AsyncClient, clock: FakeClock) -> None:
    _install(clock, rate_limit_login_username="1/15m")
    await _login(client, "distinctive-name-42")

    response = await _login(client, "distinctive-name-42")

    assert response.status_code == 429
    assert "distinctive-name-42" not in response.text
    assert all("distinctive-name-42" not in value for value in response.headers.values())


async def test_login_limits_are_independent_per_username_and_per_ip(client: AsyncClient, clock: FakeClock) -> None:
    _install(clock, rate_limit_login_ip="3/1m", rate_limit_login_username="1/15m")

    # One username used up does not block another username.
    assert (await _login(client, "alice")).status_code == 401
    assert (await _login(client, "alice")).status_code == 429
    assert (await _login(client, "bob")).status_code == 401
    # The refused attempt still passed the IP check, so this IP has now used
    # its three attempts, but another IP has its own.
    assert (await _login(client, "carol")).status_code == 429
    async with _client_from("198.51.100.7") as other:
        assert (await _login(other, "carol")).status_code == 401


async def test_an_ip_that_is_limited_does_not_use_up_the_usernames_it_tries(
    client: AsyncClient, clock: FakeClock
) -> None:
    # Otherwise one client could lock the owner out of an account faster
    # than the per-IP limit allows.
    _install(clock, rate_limit_login_ip="1/1m", rate_limit_login_username="2/15m")
    await _login(client, "x")
    for _ in range(5):
        assert (await _login(client, "agent1")).status_code == 429

    async with _client_from("198.51.100.8") as other:
        assert (await _login(other, "agent1")).status_code == 401


async def test_the_global_login_cap_holds_whatever_addresses_and_usernames_are_used(
    client: AsyncClient, clock: FakeClock
) -> None:
    # A client that can choose its address and sends a new username each
    # time passes every per-IP and per-username limit. This cap is what
    # bounds it.
    _install(clock, rate_limit_login_global="3/1m")

    statuses = []
    for i in range(4):
        async with _client_from(f"198.51.100.{i + 1}") as other:
            statuses.append((await _login(other, f"made-up-{i}")).status_code)

    assert statuses == [401, 401, 401, 429]


async def test_a_successful_login_clears_the_username_count(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], clock: FakeClock
) -> None:
    # Otherwise a short Retry-After, or a 429 before an attacker's own
    # attempts ran out, would show that the owner had logged in recently.
    await make_user(username="agent1", password="correct-password")
    _install(clock, rate_limit_login_username="3/15m")
    await _login(client, "agent1")
    await _login(client, "agent1")
    assert (await _login(client, "agent1", "correct-password")).status_code == 200
    clock.advance(600)

    statuses = [(await _login(client, "agent1")).status_code for _ in range(4)]

    assert statuses == [401, 401, 401, 429]
    assert (await _login(client, "agent1")).headers["retry-after"] == "900"


async def test_parallel_logins_for_one_username_cannot_exceed_its_limit(
    client: AsyncClient, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each attempt is counted when it arrives, before the password check, so
    # requests that overlap the slow check are still counted. The check is
    # replaced here only so the requests can overlap without sharing one
    # database session.
    _install(clock, rate_limit_login_username="3/15m")

    async def slow_failure(*args: Any) -> None:
        await asyncio.sleep(0.05)
        raise AuthenticationError()

    monkeypatch.setattr(auth_api, "authenticate", slow_failure)

    responses = await asyncio.gather(*(_login(client, "agent1") for _ in range(8)))

    assert sorted(r.status_code for r in responses) == [401] * 3 + [429] * 5


async def test_ipv6_clients_in_one_64_prefix_share_a_count(client: AsyncClient, clock: FakeClock) -> None:
    # One IPv6 subscriber is usually given a whole /64, so counting each
    # address separately would give them billions of counts.
    _install(clock, rate_limit_login_ip="2/1m")

    async with _client_from("2001:db8:1:2::1") as first, _client_from("2001:db8:1:2::ffff") as second:
        assert (await _login(first, "a")).status_code == 401
        assert (await _login(second, "b")).status_code == 401
        assert (await _login(second, "c")).status_code == 429
    async with _client_from("2001:db8:1:3::1") as other_prefix:
        assert (await _login(other_prefix, "d")).status_code == 401


@pytest.mark.parametrize(
    ("host", "key"),
    [
        ("203.0.113.9", "203.0.113.9"),
        ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
        ("2001:DB8:1:2::1", "2001:db8:1:2::/64"),
        ("::ffff:203.0.113.9", "203.0.113.9"),
        ("fe80::1%eth0", "fe80::/64"),
        ("not-an-address", "not-an-address"),
        (None, "unknown"),
    ],
)
def test_the_address_key_is_the_ipv4_address_or_the_ipv6_64_prefix(host: str | None, key: str) -> None:
    assert address_key(host) == key


async def test_the_default_login_limits_from_settings_refuse_the_11th_attempt_for_any_username(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]]
) -> None:
    # Acceptance criterion 15 with the shipped defaults rather than small
    # test limits, on the real clock. Each attempt comes from its own
    # address so only the username limit can trip.
    defaults = {name: field.default for name, field in Settings.model_fields.items() if name.startswith("rate_limit_")}
    assert defaults["rate_limit_login_username"] == "10/15m"
    app.state.rate_limits = RateLimits.from_settings(get_settings().model_copy(update=defaults))
    await make_user(username="agent1", password="correct-password")

    results: dict[str, list[Response]] = {"agent1": [], "ghost": []}
    for i in range(11):
        for j, (username, responses) in enumerate(results.items()):
            async with _client_from(f"198.51.{j}.{i + 1}") as other:
                responses.append(await _login(other, username))

    for responses in results.values():
        assert [r.status_code for r in responses] == [401] * 10 + [429]
        assert responses[10].json() == LIMITED_BODY
        assert 890 <= int(responses[10].headers["retry-after"]) <= 900


async def test_a_spoofed_x_forwarded_for_header_does_not_change_the_ip_the_app_counts(
    client: AsyncClient, clock: FakeClock
) -> None:
    # The app reads only the connection's client address. Which proxy, if
    # any, may set that address from the header is the server's setting
    # (docs/security.md), never the request's.
    _install(clock, rate_limit_login_ip="2/1m")

    statuses = [
        (
            await client.post(
                "/auth/login",
                json={"username": f"u{i}", "password": "x"},
                headers={"X-Forwarded-For": f"203.0.113.{i + 1}"},
            )
        ).status_code
        for i in range(3)
    ]

    assert statuses == [401, 401, 429]


# --- Uvicorn's proxy header handling (an assumption the deployment relies on)


async def _client_seen_by_app(trusted_hosts: str, peer: str, forwarded_for: str) -> str:
    seen: list[str] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        seen.append(scope["client"][0])

    middleware = ProxyHeadersMiddleware(inner, trusted_hosts=trusted_hosts)
    scope = {
        "type": "http",
        "client": (peer, 1234),
        "headers": [(b"x-forwarded-for", forwarded_for.encode("latin1"))],
    }
    await middleware(scope, None, None)  # type: ignore[arg-type]
    return seen[0]


async def test_uvicorn_ignores_x_forwarded_for_from_a_peer_it_does_not_trust() -> None:
    assert await _client_seen_by_app("127.0.0.1", "203.0.113.9", "198.51.100.1") == "203.0.113.9"


async def test_uvicorn_trusting_every_peer_takes_the_leftmost_x_forwarded_for_entry() -> None:
    # FORWARDED_ALLOW_IPS="*" in render.yaml relies on this. The leftmost
    # entry is the one Render says holds the real client address.
    assert await _client_seen_by_app("*", "10.0.0.5", "198.51.100.1, 172.16.0.3") == "198.51.100.1"


# --- Password reset ----------------------------------------------------------


async def _reset_request(client: AsyncClient, email: str) -> Response:
    return await client.post("/auth/password-reset/request", json={"email": email})


async def test_reset_requests_are_limited_per_email_for_existing_and_unknown_addresses_alike(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    outbox: list[SentEmail],
    clock: FakeClock,
) -> None:
    await make_user(username="agent1", email="agent1@example.com")
    _install(clock, rate_limit_reset_request_email="2/1h")

    existing = []
    unknown = []
    for i in range(3):
        async with _client_from(f"198.51.100.{i + 1}") as other:
            existing.append(await _reset_request(other, "agent1@example.com"))
            unknown.append(await _reset_request(other, "nobody@example.com"))

    assert [r.status_code for r in existing] == [202, 202, 429]
    assert [r.status_code for r in unknown] == [202, 202, 429]
    assert existing[2].json() == unknown[2].json() == LIMITED_BODY
    assert existing[2].headers["retry-after"] == unknown[2].headers["retry-after"] == "3600"
    # The limited request sent nothing, and nothing went to the unknown address.
    assert [email.to for email in outbox] == ["agent1@example.com", "agent1@example.com"]


async def test_the_per_email_limit_counts_the_address_as_the_reset_request_normalizes_it(
    client: AsyncClient, clock: FakeClock
) -> None:
    _install(clock, rate_limit_reset_request_email="1/1h")
    await _reset_request(client, "someone@example.com")

    response = await _reset_request(client, "  SomeOne@Example.COM ")

    _assert_limited(response, 3600)
    assert "someone" not in response.text.lower()


async def test_reset_requests_are_limited_per_ip(client: AsyncClient, clock: FakeClock) -> None:
    _install(clock, rate_limit_reset_request_ip="2/15m")

    statuses = [(await _reset_request(client, f"user{i}@example.com")).status_code for i in range(3)]

    assert statuses == [202, 202, 429]


async def test_reset_confirms_are_limited_per_ip_and_the_window_resets(client: AsyncClient, clock: FakeClock) -> None:
    _install(clock, rate_limit_reset_confirm_ip="2/15m")
    body = {"code": "not-a-real-code", "new_password": "new-password-123"}

    first = [(await client.post("/auth/password-reset/confirm", json=body)).status_code for _ in range(2)]
    limited = await client.post("/auth/password-reset/confirm", json=body)
    clock.advance(900)
    after = await client.post("/auth/password-reset/confirm", json=body)

    assert first == [400, 400]
    _assert_limited(limited, 900)
    assert after.status_code == 400


# --- Change password ---------------------------------------------------------


async def _change_password(client: AsyncClient, headers: dict[str, str], current: str = "wrong-password") -> Response:
    return await client.post(
        "/auth/change-password",
        json={"current_password": current, "new_password": "brand-new-password"},
        headers=headers,
    )


async def test_password_changes_are_limited_per_user_even_with_the_right_current_password(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    clock: FakeClock,
) -> None:
    # A stolen token must not allow unlimited guesses at the current
    # password for the rest of its lifetime.
    user = await make_user(username="agent1", password="correct-password")
    headers = auth_headers(user)
    _install(clock, rate_limit_change_password_user="3/15m")

    statuses = [(await _change_password(client, headers)).status_code for _ in range(3)]
    limited = await _change_password(client, headers, "correct-password")
    clock.advance(900)
    after = await _change_password(client, headers, "correct-password")

    assert statuses == [400, 400, 400]
    _assert_limited(limited, 900)
    assert after.status_code == 204


async def test_the_password_change_limit_is_per_user(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    clock: FakeClock,
) -> None:
    first = await make_user(username="agent1")
    second = await make_user(username="agent2")
    _install(clock, rate_limit_change_password_user="1/15m")
    await _change_password(client, auth_headers(first))

    assert (await _change_password(client, auth_headers(first))).status_code == 429
    assert (await _change_password(client, auth_headers(second))).status_code == 400


async def test_a_limited_password_change_never_reaches_the_password_check(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await make_user(username="agent1")
    _install(clock, rate_limit_change_password_user="1/15m")
    await _change_password(client, auth_headers(user))

    async def spy(*args: Any) -> None:
        raise AssertionError("the password check ran for a limited request")

    monkeypatch.setattr(auth_api, "change_own_password", spy)

    assert (await _change_password(client, auth_headers(user))).status_code == 429


async def test_a_password_change_without_a_valid_token_is_401_and_counts_against_no_one(
    client: AsyncClient, clock: FakeClock
) -> None:
    _install(clock, rate_limit_change_password_user="1/15m")

    statuses = [(await _change_password(client, {})).status_code for _ in range(3)]

    assert statuses == [401, 401, 401]


# --- CSV import --------------------------------------------------------------


def _csv() -> dict[str, tuple[str, bytes, str]]:
    return {"file": ("t.csv", b"ticket_id,customer,priority,status,hours\n", "text/csv")}


async def test_imports_are_limited_per_admin(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    clock: FakeClock,
) -> None:
    first_admin = await make_user(username="admin1", role=Role.ADMIN)
    second_admin = await make_user(username="admin2", role=Role.ADMIN)
    _install(clock, rate_limit_import_user="2/1h")

    first = [
        (await client.post("/tickets/import", files=_csv(), headers=auth_headers(first_admin))).status_code
        for _ in range(3)
    ]
    second = await client.post("/tickets/import", files=_csv(), headers=auth_headers(second_admin))

    assert first == [200, 200, 429]
    assert second.status_code == 200


async def test_the_import_limit_returns_retry_after_and_resets(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    clock: FakeClock,
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    _install(clock, rate_limit_import_user="1/1h")
    await client.post("/tickets/import", files=_csv(), headers=auth_headers(admin))
    clock.advance(600)

    limited = await client.post("/tickets/import", files=_csv(), headers=auth_headers(admin))
    clock.advance(3000)
    after = await client.post("/tickets/import", files=_csv(), headers=auth_headers(admin))

    _assert_limited(limited, 3000)
    assert after.status_code == 200


async def test_a_refused_import_caller_does_not_use_up_the_import_limit(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    clock: FakeClock,
) -> None:
    # The limit is keyed on the admin, so it runs after the role check, and
    # an agent or anonymous caller gets 401/403 as before.
    agent = await make_user(username="agent1", role=Role.AGENT)
    _install(clock, rate_limit_import_user="1/1h")

    statuses = [
        (await client.post("/tickets/import", files=_csv(), headers=auth_headers(agent))).status_code for _ in range(3)
    ]
    anonymous = await client.post("/tickets/import", files=_csv())

    assert statuses == [403, 403, 403]
    assert anonymous.status_code == 401
