from collections.abc import Awaitable, Callable
from functools import partial

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import InvalidTokenError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings, get_settings
from ..core.email import EmailSender, send_email
from ..core.logging import bind_user
from ..core.security import decode_access_token
from ..db import get_session
from ..models import Role, User
from ..repositories import user_repository
from ..schemas.common import INT4_MAX, NUL_MESSAGE
from .errors import validation_error

# auto_error=False is required here: FastAPI's HTTPBearer, with its default
# auto_error=True, raises 403 (not 401) when the Authorization header is
# missing entirely. FR2 requires 401 for a missing/invalid/expired token,
# so we take control of that response ourselves instead.
_bearer_scheme = HTTPBearer(auto_error=False)


def unauthorized() -> HTTPException:
    """A new exception for every 401. One shared instance would gain a
    traceback segment on each raise and keep every request's frames, bearer
    token included, alive for the life of the process."""
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> User:
    if credentials is None:
        raise unauthorized()

    try:
        payload = decode_access_token(credentials.credentials, settings)
    except InvalidTokenError:
        raise unauthorized() from None

    user_id = _user_id_from(payload["sub"])
    if user_id is None:
        raise unauthorized()
    user = await user_repository.get_by_id(session, user_id)
    if user is None or not user.is_active:
        raise unauthorized()
    # A token minted before the user's last password change carries an
    # older version and is rejected, which is what "changing your password
    # logs you out everywhere" means for a stateless token.
    if payload.get("ver") != user.token_version:
        raise unauthorized()
    bind_user(user.id, user.role.value)
    return user


def _user_id_from(subject: object) -> int | None:
    """The token's subject as a users.id, or None if it can't be one. The
    signature proves this app issued the token, not that its claims are
    well formed, so a bad subject fails closed with a 401 instead of a 500."""
    if not isinstance(subject, str) or not subject.isascii() or not subject.isdigit():
        return None
    user_id = int(subject)
    return user_id if 1 <= user_id <= INT4_MAX else None


def require_role(*roles: Role) -> Callable[[User], Awaitable[User]]:
    async def check_role(user: User = Depends(get_current_user)) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not permitted")
        return user

    return check_role


def get_email_sender(settings: Settings = Depends(get_settings)) -> EmailSender:
    return partial(send_email, settings)


async def reject_nul_in_url(request: Request) -> None:
    """App-wide dependency (src/main.py): no query or path value may hold a
    NUL character. A URL can carry one as %00, and PostgreSQL text cannot
    store or compare it, so it would reach the database as a 500. Checking
    the raw request here covers every parameter, including ones added later
    with a plain `str` type. Request bodies get the same check from
    RequestModel."""
    for name, value in request.query_params.multi_items():
        if "\x00" in name or "\x00" in value:
            raise validation_error("query", name.replace("\x00", ""), NUL_MESSAGE)
    for name, value in request.path_params.items():
        if isinstance(value, str) and "\x00" in value:
            raise validation_error("path", name, NUL_MESSAGE)
