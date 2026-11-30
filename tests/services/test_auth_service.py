import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from src.core import security
from src.core.security import hash_password
from src.models import Role, User
from src.services import auth_service
from src.services.auth_service import AuthenticationError, authenticate


async def test_an_unknown_username_is_checked_against_a_hash_at_the_current_cost(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The dummy hash must cost what a real one costs right now, or an
    # unknown username answers at a different speed than a wrong password.
    checked: list[str] = []
    real_verify = auth_service.verify_password_async

    async def recording_verify(password: str, password_hash: str) -> bool:
        checked.append(password_hash)
        return await real_verify(password, password_hash)

    monkeypatch.setattr(security, "BCRYPT_ROUNDS", 5)
    monkeypatch.setattr(auth_service, "verify_password_async", recording_verify)

    with pytest.raises(AuthenticationError):
        await authenticate(db_session, "no-such-user", "any-password")

    assert len(checked) == 1
    assert checked[0].startswith("$2b$05$")


async def _make_user(session: AsyncSession, *, username: str, password: str, is_active: bool = True) -> User:
    user = User(
        username=username,
        email=f"{username}@example.com",
        password_hash=hash_password(password),
        role=Role.AGENT,
        is_active=is_active,
    )
    session.add(user)
    await session.flush()
    return user


async def test_authenticate_succeeds_with_correct_credentials(db_session: AsyncSession) -> None:
    await _make_user(db_session, username="agent1", password="correct-password")

    user = await authenticate(db_session, "agent1", "correct-password")

    assert user.username == "agent1"


async def test_authenticate_fails_with_wrong_password(db_session: AsyncSession) -> None:
    await _make_user(db_session, username="agent1", password="correct-password")

    with pytest.raises(AuthenticationError):
        await authenticate(db_session, "agent1", "wrong-password")


async def test_authenticate_fails_with_unknown_username(db_session: AsyncSession) -> None:
    with pytest.raises(AuthenticationError):
        await authenticate(db_session, "ghost", "anything")


async def test_authenticate_fails_for_a_deactivated_user_even_with_correct_password(
    db_session: AsyncSession,
) -> None:
    await _make_user(db_session, username="agent1", password="correct-password", is_active=False)

    with pytest.raises(AuthenticationError):
        await authenticate(db_session, "agent1", "correct-password")
