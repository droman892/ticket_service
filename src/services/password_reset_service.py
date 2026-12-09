import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypeGuard

from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..core.security import hash_password_async
from ..models import PasswordResetToken
from ..repositories import password_reset_token_repository, user_repository
from .user_service import apply_password_hash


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

    # Only the newest code works (FR24), so concurrent requests for this
    # account run one at a time. Two that both found no unused code would
    # otherwise both store one. An admin email change, password change or
    # deactivation takes the same lock, so they run one at a time with
    # requests too.
    await password_reset_token_repository.lock_reset_requests(session, user.id)
    # The account is read again once that lock is held, so the checks below
    # see any admin change that committed before this request got the lock.
    # Otherwise a deactivation or an email change that committed after the
    # lookup would not stop a code going to the account or the replaced
    # address. KEY SHARE is the lock the new code's foreign key check would
    # take anyway. It does not wait on self-service password changes or
    # assignments, which take no reset lock. Only real accounts would wait
    # on such a lock, which would let response times reveal which
    # addresses are registered.
    locked = await user_repository.get_by_id_for_key_share(session, user.id)
    if locked is None or not locked.is_active or locked.email != email:
        await session.rollback()
        return None

    # An older email sitting in an inbox stops being useful the moment a
    # new one is requested. The codes are locked in the same id order a
    # confirm locks them, so the two cannot deadlock.
    await password_reset_token_repository.cancel_unused(session, user.id, datetime.now(UTC))
    # Taken after the waits above, so the code's lifetime starts now.
    now = datetime.now(UTC)

    code = secrets.token_urlsafe(32)
    session.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=_hash_code(code),
            expires_at=now + timedelta(minutes=settings.password_reset_ttl_minutes),
        )
    )
    await session.commit()
    return IssuedResetCode(email=locked.email, code=code)


def _usable(token: PasswordResetToken | None) -> TypeGuard[PasswordResetToken]:
    return token is not None and token.used_at is None and token.expires_at > datetime.now(UTC)


async def redeem_reset_code(session: AsyncSession, code: str, new_password: str) -> None:
    token_hash = _hash_code(code)
    # Checked without a lock first, so a bad code fails before the slow
    # hash runs and the hash runs before any lock is taken.
    token = await password_reset_token_repository.get_by_token_hash(session, token_hash)
    if not _usable(token):
        raise InvalidResetCodeError()
    user = await user_repository.get_by_id(session, token.user_id)
    if user is None or not user.is_active:
        raise InvalidResetCodeError()

    password_hash = await hash_password_async(new_password)

    # Then both are checked again under lock, because a deactivation or
    # another confirm may have committed while the hash ran. The user row is
    # locked first, then all of the account's unused codes in id order.
    # Locking only this code first would deadlock two confirms of two
    # unused codes for one account, because each marks the other's code
    # used. Expiry is judged against the clock again here, since the hash
    # and the lock waits take time.
    user = await user_repository.get_by_id_for_no_key_update(session, token.user_id)
    unused = await password_reset_token_repository.lock_unused_for_user(session, token.user_id)
    token = next((candidate for candidate in unused if candidate.token_hash == token_hash), None)
    if user is None or not user.is_active or not _usable(token):
        await session.rollback()
        raise InvalidResetCodeError()

    apply_password_hash(user, password_hash)
    await password_reset_token_repository.mark_all_unused_as_used(session, user.id, datetime.now(UTC))
    await session.commit()
