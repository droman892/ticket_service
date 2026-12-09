from datetime import datetime

from sqlalchemy import Integer, func, literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import PasswordResetToken

# The first half of a two-part advisory key, "tkrs" read as ASCII bytes.
# Two-part keys and the single bigint key of the admin removal lock are
# separate key spaces in PostgreSQL, so the two can never collide.
RESET_REQUEST_LOCK_CLASS = 0x746B7273


async def lock_reset_requests(session: AsyncSession, user_id: int) -> None:
    """Serialize reset requests for one account until the transaction ends.
    Two requests that both find no unused code would otherwise both insert
    one, and FR24 allows one working code. A row lock cannot do this
    because there may be no code row to lock yet. A user row lock that
    conflicted with password changes would let response times reveal which
    addresses are registered. Besides reset requests, only an admin change
    that cancels the account's codes takes this lock, before the user row,
    so a request issues no code that such a change cannot see. A request
    therefore waits only while another request or such a change for the
    same account runs."""
    await session.execute(
        select(func.pg_advisory_xact_lock(literal(RESET_REQUEST_LOCK_CLASS, Integer), literal(user_id, Integer)))
    )


async def get_by_token_hash(session: AsyncSession, token_hash: str) -> PasswordResetToken | None:
    result = await session.execute(select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash))
    return result.scalar_one_or_none()


async def lock_unused_for_user(session: AsyncSession, user_id: int) -> list[PasswordResetToken]:
    """Locks every unused code of the account until the transaction ends,
    always in id order. Requests and confirms all lock codes through here
    before they change any, so two of them can never hold codes the other
    is waiting for. A code another transaction marks used while this one
    waits drops out of the result, so two confirms of one code cannot both
    see it unused (FR25: a code works once)."""
    result = await session.execute(
        select(PasswordResetToken)
        .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
        .order_by(PasswordResetToken.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def cancel_unused(session: AsyncSession, user_id: int, used_at: datetime) -> None:
    """Locks every unused code of the account and marks them used. The
    caller must already hold the user row (see the lock order in
    `docs/adr/0002-password-changes-and-email-reset.md`). The update is a
    new statement, so under READ COMMITTED it also catches a code that a
    request committed while the lock waited."""
    await lock_unused_for_user(session, user_id)
    await mark_all_unused_as_used(session, user_id, used_at)


async def mark_all_unused_as_used(session: AsyncSession, user_id: int, used_at: datetime) -> None:
    await session.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
        .values(used_at=used_at)
    )
