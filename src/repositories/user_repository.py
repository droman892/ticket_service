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


async def get_by_id_fresh(session: AsyncSession, user_id: int) -> User | None:
    """The user's latest committed state, without a lock. Unlike get_by_id,
    it replaces a copy the session already holds (populate_existing)."""
    result = await session.execute(select(User).where(User.id == user_id).execution_options(populate_existing=True))
    return result.scalar_one_or_none()


async def get_by_id_for_share(session: AsyncSession, user_id: int) -> User | None:
    """The user's latest committed state, with the row share-locked until
    the transaction ends, so no other transaction can change it meanwhile.
    populate_existing makes the read replace a copy the session already
    holds (the caller's own account, for example), which would otherwise be
    returned as it was first loaded."""
    result = await session.execute(
        select(User).where(User.id == user_id).with_for_update(read=True).execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def get_by_id_for_no_key_update(session: AsyncSession, user_id: int) -> User | None:
    """The user's latest committed state, with the row locked against every
    other change until the transaction ends. FOR NO KEY UPDATE rather than
    FOR UPDATE, so rows that reference the user can still be written
    meanwhile, because their foreign key checks take only KEY SHARE. A
    FOR SHARE reader, such as a ticket assignment validating its agent,
    still waits for the commit. It is only for a caller that changes no key
    column. Changing email (a unique column) needs FOR UPDATE instead,
    because upgrading the lock after taking this one is the ordering hazard
    `docs/adr/0004-admin-removal-locking.md` warns about. populate_existing
    replaces a copy the session already holds, as in get_by_id_for_share."""
    result = await session.execute(
        select(User).where(User.id == user_id).with_for_update(key_share=True).execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def get_by_id_for_key_share(session: AsyncSession, user_id: int) -> User | None:
    """The user's latest committed state, with FOR KEY SHARE held until the
    transaction ends. That is the lock a foreign key check on an inserted
    row takes anyway. It waits only for a change to a key column (email),
    never for a password change, a deactivation or an assignment.
    populate_existing replaces a copy the session already holds."""
    result = await session.execute(
        select(User)
        .where(User.id == user_id)
        .with_for_update(read=True, key_share=True)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def list_all(session: AsyncSession) -> list[User]:
    result = await session.execute(select(User).order_by(User.id))
    return list(result.scalars().all())


async def list_agents(session: AsyncSession) -> list[User]:
    """Deactivated agents included, because their tickets stay assigned to them (FR21)."""
    result = await session.execute(select(User).where(User.role == Role.AGENT).order_by(User.username))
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
