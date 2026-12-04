from sqlalchemy import BigInteger, func, literal, select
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


# Any fixed bigint works as long as nothing else takes an advisory lock
# with the same key. This one is "tkt_admn" read as ASCII bytes, which keeps
# it recognisable in pg_locks (objid holds the low 32 bits).
ADMIN_REMOVAL_LOCK_KEY = 0x746B745F61646D6E


async def lock_admin_removals(session: AsyncSession) -> None:
    """Serialize every change that removes admin access, until the
    transaction ends. Two admins who each demote the other would otherwise
    both count one other admin left and both succeed, leaving none. The
    holder must take no further row locks after this one and never wait on
    another removal (see `docs/adr/0004-admin-removal-locking.md`)."""
    # BigInteger because the asyncpg dialect casts an Integer bind to int4,
    # which the key does not fit.
    await session.execute(select(func.pg_advisory_xact_lock(literal(ADMIN_REMOVAL_LOCK_KEY, BigInteger))))


async def count_active_admins_other_than(session: AsyncSession, user_id: int) -> int:
    result = await session.execute(
        select(func.count())
        .select_from(User)
        .where(User.role == Role.ADMIN, User.is_active.is_(True), User.id != user_id)
    )
    return result.scalar_one()
