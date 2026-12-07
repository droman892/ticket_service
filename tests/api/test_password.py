import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.api.deps import get_email_sender
from src.config import get_settings
from src.core import email
from src.main import app
from src.models import PasswordResetToken, Role, User
from tests.conftest import SentEmail


def _code_from(email: SentEmail) -> str:
    match = re.search(r"Reset code: (\S+)", email.body)
    assert match is not None, email.body
    return match.group(1)


async def _login(client: AsyncClient, username: str, password: str) -> int:
    response = await client.post("/auth/login", json={"username": username, "password": password})
    return response.status_code


# --- change password (logged in) ---


async def test_user_can_change_their_own_password_and_is_logged_out_everywhere(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1", role=Role.AGENT, password="old-password")
    headers = auth_headers(agent)

    response = await client.post(
        "/auth/change-password",
        json={"current_password": "old-password", "new_password": "new-password"},
        headers=headers,
    )

    assert response.status_code == 204
    assert (await client.get("/tickets", headers=headers)).status_code == 401
    assert await _login(client, "agent1", "old-password") == 401
    assert await _login(client, "agent1", "new-password") == 200


async def test_admin_can_change_their_own_password_the_same_way(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN, password="old-password")

    response = await client.post(
        "/auth/change-password",
        json={"current_password": "old-password", "new_password": "new-password"},
        headers=auth_headers(admin),
    )

    assert response.status_code == 204
    assert await _login(client, "admin1", "new-password") == 200


async def test_change_password_rejects_a_wrong_current_password(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1", password="old-password")
    headers = auth_headers(agent)

    response = await client.post(
        "/auth/change-password",
        json={"current_password": "a-wrong-guess", "new_password": "new-password"},
        headers=headers,
    )

    assert response.status_code == 400
    assert (await client.get("/tickets", headers=headers)).status_code == 200
    assert await _login(client, "agent1", "old-password") == 200


async def test_change_password_enforces_the_password_rules(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
) -> None:
    agent = await make_user(username="agent1", password="old-password")

    response = await client.post(
        "/auth/change-password",
        json={"current_password": "old-password", "new_password": "short"},
        headers=auth_headers(agent),
    )

    assert response.status_code == 422


async def test_change_password_requires_login(client: AsyncClient) -> None:
    response = await client.post(
        "/auth/change-password", json={"current_password": "old-password", "new_password": "new-password"}
    )

    assert response.status_code == 401


# --- forgot password: request a code ---


async def test_reset_request_emails_a_code_to_an_active_user(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], outbox: list[SentEmail]
) -> None:
    await make_user(username="agent1", email="agent1@example.com")

    response = await client.post("/auth/password-reset/request", json={"email": "Agent1@Example.com"})

    assert response.status_code == 202
    assert len(outbox) == 1
    assert outbox[0].to == "agent1@example.com"
    assert _code_from(outbox[0])


async def test_reset_request_looks_identical_whether_or_not_the_account_exists(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], outbox: list[SentEmail]
) -> None:
    await make_user(username="agent1", email="agent1@example.com")
    await make_user(username="gone", email="gone@example.com", is_active=False)

    known = await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})
    unknown = await client.post("/auth/password-reset/request", json={"email": "nobody@example.com"})
    deactivated = await client.post("/auth/password-reset/request", json={"email": "gone@example.com"})

    assert known.status_code == unknown.status_code == deactivated.status_code == 202
    assert known.json() == unknown.json() == deactivated.json()
    assert [email.to for email in outbox] == ["agent1@example.com"]


async def test_an_smtp_failure_does_not_change_the_reset_response_or_reach_the_client(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The app's real sender this time (the outbox override is removed), with
    # a mail server that refuses every connection. A failure that raised, or
    # that ran before the response, would turn the known address into a 500
    # and reveal that it exists.
    attempts: list[str] = []

    def refuse(host: str, port: int, timeout: float) -> None:
        attempts.append(host)
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(email.smtplib, "SMTP", refuse)
    app.dependency_overrides.pop(get_email_sender)
    await make_user(username="agent1", email="agent1@example.com")

    with caplog.at_level(logging.ERROR, logger=email.__name__):
        known = await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})
        unknown = await client.post("/auth/password-reset/request", json={"email": "nobody@example.com"})

    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert attempts == [get_settings().smtp_host]
    assert [record.getMessage() for record in caplog.records] == [
        "Failed to send email 'Your Ticket Service password reset code' to agent1@example.com"
    ]
    assert "Reset code" not in caplog.text


async def test_reset_code_is_stored_hashed_not_in_plaintext(
    client: AsyncClient,
    db_session: AsyncSession,
    make_user: Callable[..., Awaitable[User]],
    outbox: list[SentEmail],
) -> None:
    await make_user(username="agent1", email="agent1@example.com")

    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})

    stored_hashes = (await db_session.execute(select(PasswordResetToken.token_hash))).scalars().all()
    assert len(stored_hashes) == 1
    assert stored_hashes[0] != _code_from(outbox[0])


# --- forgot password: redeem the code ---


async def test_reset_code_sets_a_new_password_and_logs_the_user_out_everywhere(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    outbox: list[SentEmail],
) -> None:
    agent = await make_user(username="agent1", email="agent1@example.com", password="old-password")
    old_headers = auth_headers(agent)
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})

    response = await client.post(
        "/auth/password-reset/confirm", json={"code": _code_from(outbox[0]), "new_password": "new-password"}
    )

    assert response.status_code == 204
    assert await _login(client, "agent1", "new-password") == 200
    assert await _login(client, "agent1", "old-password") == 401
    assert (await client.get("/tickets", headers=old_headers)).status_code == 401


async def test_reset_code_works_only_once(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], outbox: list[SentEmail]
) -> None:
    await make_user(username="agent1", email="agent1@example.com")
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})
    code = _code_from(outbox[0])

    first = await client.post("/auth/password-reset/confirm", json={"code": code, "new_password": "new-password"})
    second = await client.post("/auth/password-reset/confirm", json={"code": code, "new_password": "another-password"})

    assert first.status_code == 204
    assert second.status_code == 400
    assert await _login(client, "agent1", "new-password") == 200


async def test_requesting_a_new_code_invalidates_the_previous_one(
    client: AsyncClient, make_user: Callable[..., Awaitable[User]], outbox: list[SentEmail]
) -> None:
    await make_user(username="agent1", email="agent1@example.com")
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})
    older, newer = _code_from(outbox[0]), _code_from(outbox[1])

    stale = await client.post("/auth/password-reset/confirm", json={"code": older, "new_password": "new-password"})
    fresh = await client.post("/auth/password-reset/confirm", json={"code": newer, "new_password": "new-password"})

    assert stale.status_code == 400
    assert fresh.status_code == 204


async def test_an_admin_email_change_cancels_a_code_already_sent_to_the_old_address(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    outbox: list[SentEmail],
) -> None:
    # The old inbox may be the reason the address is being replaced.
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", email="agent1@example.com", password="old-password")
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})

    patched = await client.patch(f"/users/{agent.id}", json={"email": "new@example.com"}, headers=auth_headers(admin))
    response = await client.post(
        "/auth/password-reset/confirm", json={"code": _code_from(outbox[0]), "new_password": "attacker-password"}
    )

    assert patched.status_code == 200
    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid or expired reset code"}
    assert await _login(client, "agent1", "old-password") == 200


async def test_an_admin_password_change_cancels_a_code_already_sent(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    outbox: list[SentEmail],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", email="agent1@example.com")
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})

    patched = await client.patch(
        f"/users/{agent.id}", json={"password": "admin-set-password"}, headers=auth_headers(admin)
    )
    response = await client.post(
        "/auth/password-reset/confirm", json={"code": _code_from(outbox[0]), "new_password": "attacker-password"}
    )

    assert patched.status_code == 200
    assert response.status_code == 400
    assert await _login(client, "agent1", "admin-set-password") == 200


async def test_a_self_service_password_change_keeps_a_code_already_sent(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    outbox: list[SentEmail],
) -> None:
    # Cancelling it would let whoever knows the old password block the
    # owner's reset by changing the password again and again.
    agent = await make_user(username="agent1", email="agent1@example.com", password="old-password")
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})

    changed = await client.post(
        "/auth/change-password",
        json={"current_password": "old-password", "new_password": "new-password"},
        headers=auth_headers(agent),
    )
    response = await client.post(
        "/auth/password-reset/confirm", json={"code": _code_from(outbox[0]), "new_password": "reset-password"}
    )

    assert changed.status_code == 204
    assert response.status_code == 204
    assert await _login(client, "agent1", "reset-password") == 200


async def test_deactivating_an_account_cancels_a_code_already_sent(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    outbox: list[SentEmail],
) -> None:
    # Otherwise a code in a compromised inbox would work again as soon as
    # the account was reactivated.
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", email="agent1@example.com", password="old-password")
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})

    deactivated = await client.patch(f"/users/{agent.id}", json={"is_active": False}, headers=auth_headers(admin))
    reactivated = await client.patch(f"/users/{agent.id}", json={"is_active": True}, headers=auth_headers(admin))
    response = await client.post(
        "/auth/password-reset/confirm", json={"code": _code_from(outbox[0]), "new_password": "attacker-password"}
    )

    assert deactivated.status_code == 200
    assert reactivated.status_code == 200
    assert response.status_code == 400
    assert await _login(client, "agent1", "old-password") == 200


async def test_an_admin_edit_that_changes_neither_email_nor_password_keeps_a_sent_code(
    client: AsyncClient,
    make_user: Callable[..., Awaitable[User]],
    auth_headers: Callable[[User], dict[str, str]],
    outbox: list[SentEmail],
) -> None:
    admin = await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1", email="agent1@example.com")
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})

    patched = await client.patch(
        f"/users/{agent.id}", json={"email": "agent1@example.com", "role": "agent"}, headers=auth_headers(admin)
    )
    response = await client.post(
        "/auth/password-reset/confirm", json={"code": _code_from(outbox[0]), "new_password": "new-password"}
    )

    assert patched.status_code == 200
    assert response.status_code == 204


async def test_expired_reset_code_is_rejected(
    client: AsyncClient,
    db_session: AsyncSession,
    make_user: Callable[..., Awaitable[User]],
    outbox: list[SentEmail],
) -> None:
    await make_user(username="agent1", email="agent1@example.com", password="old-password")
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})
    await db_session.execute(
        update(PasswordResetToken).values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    )

    response = await client.post(
        "/auth/password-reset/confirm", json={"code": _code_from(outbox[0]), "new_password": "new-password"}
    )

    assert response.status_code == 400
    assert await _login(client, "agent1", "old-password") == 200


async def test_reset_code_is_rejected_if_the_account_was_deactivated_after_it_was_sent(
    client: AsyncClient,
    db_session: AsyncSession,
    make_user: Callable[..., Awaitable[User]],
    outbox: list[SentEmail],
) -> None:
    agent = await make_user(username="agent1", email="agent1@example.com")
    await client.post("/auth/password-reset/request", json={"email": "agent1@example.com"})
    agent.is_active = False
    await db_session.flush()

    response = await client.post(
        "/auth/password-reset/confirm", json={"code": _code_from(outbox[0]), "new_password": "new-password"}
    )

    assert response.status_code == 400


async def test_unknown_reset_code_is_rejected(client: AsyncClient) -> None:
    response = await client.post(
        "/auth/password-reset/confirm", json={"code": "made-up-code", "new_password": "new-password"}
    )

    assert response.status_code == 400
