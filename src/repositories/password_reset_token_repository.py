from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import PasswordResetToken


async def get_by_token_hash_for_update(session: AsyncSession, token_hash: str) -> PasswordResetToken | None:
    """Locks the token row until the transaction ends, so two requests
    redeeming the same code at once can't both read it as unused. The
    second waits, then sees it used (FR25: a code works once)."""
    result = await session.execute(
        select(PasswordResetToken)
        .where(PasswordResetToken.token_hash == token_hash)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def mark_all_unused_as_used(session: AsyncSession, user_id: int, used_at: datetime) -> None:
    await session.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.user_id == user_id, PasswordResetToken.used_at.is_(None))
        .values(used_at=used_at)
    )
