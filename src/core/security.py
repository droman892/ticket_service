from datetime import UTC, datetime, timedelta
from typing import Any

import bcrypt
import jwt
from starlette.concurrency import run_in_threadpool

from ..config import Settings

# bcrypt's cost factor: each step doubles the time a hash takes. 12 is
# about 0.3 s on a current laptop, slow enough to make guessing expensive.
# A module constant (not a setting) so tests can lower it for speed
# without the app ever reading a weaker value from the environment.
BCRYPT_ROUNDS = 12

# bcrypt only reads the first 72 bytes of a password, and bcrypt 5 raises
# instead of silently truncating. Bytes, not characters: "é" is 2 bytes.
BCRYPT_MAX_BYTES = 72


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(BCRYPT_ROUNDS)).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    # Truncating here, rather than rejecting, keeps login from crashing on
    # an over-long guess and matches what bcrypt 4 did silently, so hashes
    # created before the 72-byte rule still verify. New passwords can't
    # exceed the limit (schemas.user.Password), so this only ever affects
    # wrong guesses and those older hashes.
    return bcrypt.checkpw(password.encode("utf-8")[:BCRYPT_MAX_BYTES], password_hash.encode("utf-8"))


# Async callers must use these. bcrypt is CPU-bound and deliberately slow,
# and called directly from a coroutine it would block the event loop, and
# with it every other request the process is serving, for the whole hash.
# A worker thread lets other requests run meanwhile (bcrypt releases the
# GIL while hashing).


async def hash_password_async(password: str) -> str:
    return await run_in_threadpool(hash_password, password)


async def verify_password_async(password: str, password_hash: str) -> bool:
    return await run_in_threadpool(verify_password, password, password_hash)


def create_access_token(*, user_id: int, role: str, token_version: int, settings: Settings) -> str:
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "role": role,
        "ver": token_version,
        "iat": now,
        "exp": now + timedelta(minutes=settings.jwt_ttl_minutes),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def decode_access_token(token: str, settings: Settings) -> dict[str, Any]:
    """Raises jwt.InvalidTokenError (or a subclass, e.g. ExpiredSignatureError)
    on any invalid, tampered, or expired token — callers should catch that
    base class rather than individual subclasses. The required claims are
    checked here, so a validly signed token missing one is still rejected
    rather than crashing the caller on a missing key."""
    return jwt.decode(
        token, settings.jwt_secret, algorithms=["HS256"], options={"require": ["sub", "ver", "exp", "iat"]}
    )
