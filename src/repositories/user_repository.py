from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Role, User


async def get_by_username(session: AsyncSession, username: str) -> User | None:
    result = await session.execute(select(User).where(User.username == username))
    return result.scalar_one_or_none()


async def get_by_email(session: AsyncSession, email: str) -> User | None:
    result = await session.execute(select(User).where(User.email == email))
    return result.scalar_one_or_none()


async def get_by_id(session: AsyncSession, user_id: int) -> User | None:
    return await session.get(User, user_id)


async def list_all(session: AsyncSession) -> list[User]:
    result = await session.execute(select(User).order_by(User.id))
    return list(result.scalars().all())


async def lock_active_admin_ids(session: AsyncSession) -> list[int]:
    """Ids of every active admin, with their rows locked until the
    transaction ends. A plain count would let two admins who each demote
    the other both see one other admin left and both succeed, leaving
    none. Locking makes the second wait and then count again."""
    result = await session.execute(
        select(User.id)
        .where(User.role == Role.ADMIN, User.is_active.is_(True))
        .order_by(User.id)
        .with_for_update()
    )
    return list(result.scalars().all())
