import bcrypt
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings
from ..core import security
from ..core.security import create_access_token, verify_password_async
from ..models import User
from ..repositories import user_repository

# bcrypt is deliberately slow (~100ms). If we only ran it when a matching
# user existed, "unknown username" requests would return noticeably faster
# than "wrong password" requests, letting an attacker enumerate valid
# usernames purely by timing. Checking the submitted password against a
# fixed dummy hash when no user is found keeps the response time roughly
# constant either way.
# Computed at import for the configured cost, so no login has to build it.
# Built lazily instead, the first unknown-username login after each start
# would pay a hash plus a verify, twice a wrong password's time.
_dummy_hashes: dict[int, str] = {
    security.BCRYPT_ROUNDS: bcrypt.hashpw(b"no-such-user", bcrypt.gensalt(security.BCRYPT_ROUNDS)).decode("utf-8")
}


async def _dummy_hash() -> str:
    """The dummy hash at the cost factor new hashes use right now. The cost
    is looked up at call time, so the timing still matches if
    security.BCRYPT_ROUNDS changes after import (as the test suite does).
    Only then is a new dummy hash computed."""
    rounds = security.BCRYPT_ROUNDS
    if rounds not in _dummy_hashes:
        _dummy_hashes[rounds] = await security.hash_password_async("no-such-user")
    return _dummy_hashes[rounds]


class AuthenticationError(Exception):
    """Raised for any login failure. Deliberately generic: callers must not
    distinguish 'unknown user' from 'wrong password' from 'deactivated'
    (FR1, FR20) — that distinction is exactly what a generic 401 hides."""


async def authenticate(session: AsyncSession, username: str, password: str) -> User:
    user = await user_repository.get_by_username(session, username)
    password_hash = user.password_hash if user is not None else await _dummy_hash()
    password_ok = await verify_password_async(password, password_hash)

    if user is None or not user.is_active or not password_ok:
        raise AuthenticationError()
    return user


def issue_token(user: User, settings: Settings) -> str:
    return create_access_token(
        user_id=user.id, role=user.role.value, token_version=user.token_version, settings=settings
    )
