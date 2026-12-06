"""Two password changes to one user at the same time.

Each change must revoke every token issued before it. If both read
token_version as N and each writes N + 1, the second change leaves valid
any token issued between the two, which it was meant to revoke.
"""

from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.core.security import hash_password
from src.models import User
from src.services.user_service import apply_password_hash


async def test_two_password_changes_that_read_the_same_version_both_count(
    session_factory: async_sessionmaker[AsyncSession], make_committed_user: Callable[..., Awaitable[User]]
) -> None:
    user = await make_committed_user(username="agent1")
    start = user.token_version

    async with session_factory() as first, session_factory() as second:
        # Both load the row before either writes, as two requests do when
        # neither locks it.
        first_copy = await first.get(User, user.id)
        second_copy = await second.get(User, user.id)
        assert first_copy is not None and second_copy is not None
        assert first_copy.token_version == second_copy.token_version == start

        apply_password_hash(first_copy, hash_password("first-password"))
        apply_password_hash(second_copy, hash_password("second-password"))
        # Committed one after the other, so the second UPDATE never waits
        # on the first's row lock.
        await first.commit()
        await second.commit()

    async with session_factory() as session:
        stored = await session.get(User, user.id)
    assert stored is not None
    assert stored.token_version == start + 2


async def test_the_version_is_readable_right_after_a_password_change(
    session_factory: async_sessionmaker[AsyncSession], make_committed_user: Callable[..., Awaitable[User]]
) -> None:
    # A caller that issues a token after the change reads token_version from
    # the object. It must be the stored value, and reading it must not need
    # another round trip that async code cannot make implicitly.
    user = await make_committed_user(username="agent1")
    start = user.token_version

    async with session_factory() as session:
        loaded = await session.get(User, user.id)
        assert loaded is not None
        apply_password_hash(loaded, hash_password("new-password"))
        await session.commit()

        assert loaded.token_version == start + 1
