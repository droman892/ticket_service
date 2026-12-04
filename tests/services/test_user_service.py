from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.security import verify_password
from src.models import Role, User
from src.repositories import user_repository
from src.schemas.user import UserCreate, UserUpdate
from src.services import user_service
from src.services.user_service import (
    DuplicateUserError,
    IncorrectPasswordError,
    change_own_password,
    create_user,
    update_user,
)


async def test_create_user_hashes_the_password_and_returns_the_user(db_session: AsyncSession) -> None:
    user = await create_user(
        db_session,
        UserCreate(username="agent1", email="agent1@example.com", password="a-real-password", role=Role.AGENT),
    )

    assert user.id is not None
    assert user.password_hash != "a-real-password"
    assert verify_password("a-real-password", user.password_hash)


async def test_create_user_rejects_a_duplicate_username(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    await make_user(username="agent1")

    with pytest.raises(DuplicateUserError):
        await create_user(
            db_session,
            UserCreate(username="agent1", email="agent1@example.com", password="a-real-password", role=Role.AGENT),
        )


async def test_update_user_can_change_role_and_deactivate(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    user = await make_user(role=Role.AGENT, is_active=True)

    updated = await update_user(db_session, user, UserUpdate(role=Role.ADMIN, is_active=False))

    assert updated.role is Role.ADMIN
    assert updated.is_active is False


async def test_update_user_can_reset_the_password(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    user = await make_user(password="old-password")

    updated = await update_user(db_session, user, UserUpdate(password="new-password"))

    assert verify_password("new-password", updated.password_hash)
    assert not verify_password("old-password", updated.password_hash)


async def test_update_user_leaves_fields_untouched_when_not_given(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    user = await make_user(role=Role.AGENT, is_active=True)

    updated = await update_user(db_session, user, UserUpdate())

    assert updated.role is Role.AGENT
    assert updated.is_active is True


async def test_create_user_rejects_a_duplicate_email(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    await make_user(username="agent1", email="shared@example.com")

    with pytest.raises(DuplicateUserError):
        await create_user(
            db_session,
            UserCreate(username="agent2", email="shared@example.com", password="a-real-password", role=Role.AGENT),
        )


async def test_update_user_rejects_an_email_already_in_use(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    await make_user(username="agent1", email="taken@example.com")
    other = await make_user(username="agent2")

    with pytest.raises(DuplicateUserError):
        await update_user(db_session, other, UserUpdate(email="taken@example.com"))


async def test_create_user_lets_a_violation_of_another_constraint_propagate(db_session: AsyncSession) -> None:
    # Only the username and email unique indexes mean "already exists".
    # UserCreate requires every column, so no request reaches this path.
    # model_construct skips that validation to stand in for a constraint
    # the schema doesn't mirror, which must not come back as a 409.
    data = UserCreate.model_construct(username=None, email="agent1@example.com", password="pw", role=Role.AGENT)

    with pytest.raises(IntegrityError, match="username"):
        await create_user(db_session, data)


async def test_update_user_lets_a_violation_of_another_constraint_propagate(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    # UserUpdate can't null a column, so a pending change made elsewhere in
    # the same session stands in for a non-unique violation at the flush.
    # An email change takes no admin locks, so nothing flushes before
    # update_user's own flush.
    user = await make_user(username="agent1")
    user.username = None  # type: ignore[assignment]

    with pytest.raises(IntegrityError, match="username"):
        await update_user(db_session, user, UserUpdate(email="new@example.com"))


async def test_a_pending_change_to_the_target_is_flushed_before_the_admin_check(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    # The re-read of the target expires its unflushed attributes, so an
    # edit made to it earlier in the same session must reach the database
    # first or it would be silently discarded.
    user = await make_user(username="agent1")
    user.username = None  # type: ignore[assignment]

    with pytest.raises(IntegrityError, match="username"):
        await update_user(db_session, user, UserUpdate(is_active=False))

    assert not db_session.in_transaction()


@pytest.mark.parametrize(
    "data",
    [UserUpdate(is_active=False), UserUpdate(role=Role.ADMIN)],
    ids=["a change the admin check reads the target for", "a change the admin check skips"],
)
async def test_a_pending_duplicate_email_is_reported_whichever_fields_the_update_sets(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]], data: UserUpdate
) -> None:
    # The admin check flushes pending changes early on some paths only.
    # That flush must roll back and map a duplicate the same way the
    # update's own flush does, or the result depends on which fields are set.
    await make_user(username="agent1", email="taken@example.com")
    user = await make_user(username="agent2")
    user.email = "taken@example.com"

    with pytest.raises(DuplicateUserError) as raised:
        await update_user(db_session, user, data)

    assert raised.value.field == "email"
    assert not db_session.in_transaction()


async def test_deactivating_an_agent_takes_no_admin_removal_lock(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]], monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_user(username="admin1", role=Role.ADMIN)
    agent = await make_user(username="agent1")
    calls = _spy_on_lock_admin_removals(monkeypatch)

    await update_user(db_session, agent, UserUpdate(is_active=False))

    assert calls == []


async def test_demoting_an_admin_takes_the_admin_removal_lock_once(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]], monkeypatch: pytest.MonkeyPatch
) -> None:
    await make_user(username="admin1", role=Role.ADMIN)
    admin2 = await make_user(username="admin2", role=Role.ADMIN)
    calls = _spy_on_lock_admin_removals(monkeypatch)

    await update_user(db_session, admin2, UserUpdate(role=Role.AGENT))

    assert calls == [db_session]


async def test_a_removal_that_sets_a_password_hashes_it_before_taking_the_removal_lock(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # bcrypt is deliberately slow. Hashing under the removal lock would make
    # every other admin removal wait for it.
    await make_user(username="admin1", role=Role.ADMIN)
    admin2 = await make_user(username="admin2", role=Role.ADMIN, password="old-password")
    before = admin2.token_version
    events: list[str] = []
    real_hash = user_service.hash_password_async
    real_lock = user_repository.lock_admin_removals

    async def hash_spy(password: str) -> str:
        password_hash = await real_hash(password)
        events.append("hashed")
        return password_hash

    async def lock_spy(session: AsyncSession) -> None:
        events.append("locked")
        await real_lock(session)

    monkeypatch.setattr(user_service, "hash_password_async", hash_spy)
    monkeypatch.setattr(user_repository, "lock_admin_removals", lock_spy)

    updated = await update_user(db_session, admin2, UserUpdate(role=Role.AGENT, password="new-password"))

    assert events == ["hashed", "locked"]
    assert updated.role is Role.AGENT
    assert verify_password("new-password", updated.password_hash)
    assert updated.token_version == before + 1


def _spy_on_lock_admin_removals(monkeypatch: pytest.MonkeyPatch) -> list[AsyncSession]:
    calls: list[AsyncSession] = []
    real = user_repository.lock_admin_removals

    async def spy(session: AsyncSession) -> None:
        calls.append(session)
        await real(session)

    monkeypatch.setattr(user_repository, "lock_admin_removals", spy)
    return calls


async def test_every_password_change_increments_the_token_version(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    user = await make_user(password="old-password")
    before = user.token_version

    await update_user(db_session, user, UserUpdate(password="admin-set-password"))
    await change_own_password(db_session, user, "admin-set-password", "self-set-password")

    assert user.token_version == before + 2


async def test_change_own_password_rejects_a_wrong_current_password(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    user = await make_user(password="old-password")
    before = user.token_version

    with pytest.raises(IncorrectPasswordError):
        await change_own_password(db_session, user, "not-my-password", "new-password")

    assert verify_password("old-password", user.password_hash)
    assert user.token_version == before


async def test_changing_only_the_email_keeps_existing_tokens_valid(
    db_session: AsyncSession, make_user: Callable[..., Awaitable[User]]
) -> None:
    user = await make_user()
    before = user.token_version

    await update_user(db_session, user, UserUpdate(email="new@example.com"))

    assert user.token_version == before
