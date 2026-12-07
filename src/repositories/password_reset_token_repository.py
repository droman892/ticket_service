from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import PasswordResetToken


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


async def mark_all_unused_as_used(session: AsyncSession, user_id: int, used_at: datetime) -> None:
    await session.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
        .values(used_at=used_at)
    )
