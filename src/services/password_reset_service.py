import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..models import PasswordResetToken
from ..repositories import password_reset_token_repository, user_repository
from .user_service import set_password


class InvalidResetCodeError(Exception):
    """Unknown, expired, already used, or the account is deactivated.
    Deliberately one error: telling them apart would tell a caller which
    codes are real."""


@dataclass
class IssuedResetCode:
    email: str
    code: str


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


async def issue_reset_code(session: AsyncSession, email: str, settings: Settings) -> IssuedResetCode | None:
    """Returns the plaintext code for the caller to email, or None when no
    active account has this address. The route treats both outcomes the
    same, so a caller can't use this endpoint to discover accounts."""
    user = await user_repository.get_by_email(session, email)
    if user is None or not user.is_active:
        return None

    now = datetime.now(timezone.utc)
    # Only the newest code works. An older email sitting in an inbox
    # stops being useful the moment a new one is requested.
    await password_reset_token_repository.mark_all_unused_as_used(session, user.id, now)

    code = secrets.token_urlsafe(32)
    session.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=_hash_code(code),
            expires_at=now + timedelta(minutes=settings.password_reset_ttl_minutes),
        )
    )
    await session.commit()
    return IssuedResetCode(email=user.email, code=code)


async def redeem_reset_code(session: AsyncSession, code: str, new_password: str) -> None:
    token = await password_reset_token_repository.get_by_token_hash(session, _hash_code(code))
    now = datetime.now(timezone.utc)
    if token is None or token.used_at is not None or token.expires_at <= now:
        raise InvalidResetCodeError()

    user = await user_repository.get_by_id(session, token.user_id)
    if user is None or not user.is_active:
        raise InvalidResetCodeError()

    set_password(user, new_password)
    await password_reset_token_repository.mark_all_unused_as_used(session, user.id, now)
    await session.commit()
