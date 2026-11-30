from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.api import deps
from src.api.deps import get_current_user, require_role
from src.config import get_settings
from src.core.security import create_access_token, hash_password
from src.models import Role, User


async def _make_user(session: AsyncSession, *, role: Role = Role.AGENT, is_active: bool = True) -> User:
    user = User(username="u", email="u@example.com", password_hash=hash_password("pw"), role=role, is_active=is_active)
    session.add(user)
    await session.flush()
    return user


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


async def test_get_current_user_returns_the_user_for_a_valid_token(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    settings = get_settings()
    token = create_access_token(
        user_id=user.id, role=user.role.value, token_version=user.token_version, settings=settings
    )

    result = await get_current_user(credentials=_bearer(token), session=db_session, settings=settings)

    assert result.id == user.id


async def test_get_current_user_rejects_missing_credentials(db_session: AsyncSession) -> None:
    with pytest.raises(HTTPException) as exc_info:
        await get_current_user(credentials=None, session=db_session, settings=get_settings())

    assert exc_info.value.status_code == 401


async def test_get_current_user_rejects_a_token_with_a_bad_signature(db_session: AsyncSession) -> None:
    forged = jwt.encode({"sub": "1", "role": "agent"}, "a-completely-different-32-byte-secret", algorithm="HS256")

    with pytest.raises(HTTPException) as exc_info:
        await get_current_user(credentials=_bearer(forged), session=db_session, settings=get_settings())

    assert exc_info.value.status_code == 401


async def test_get_current_user_rejects_a_deactivated_user_even_with_a_valid_token(
    db_session: AsyncSession,
) -> None:
    user = await _make_user(db_session, is_active=False)
    settings = get_settings()
    token = create_access_token(
        user_id=user.id, role=user.role.value, token_version=user.token_version, settings=settings
    )

    with pytest.raises(HTTPException) as exc_info:
        await get_current_user(credentials=_bearer(token), session=db_session, settings=settings)

    assert exc_info.value.status_code == 401


async def test_require_role_allows_a_matching_role(db_session: AsyncSession) -> None:
    user = await _make_user(db_session, role=Role.ADMIN)
    check = require_role(Role.ADMIN)

    assert await check(user=user) is user


async def test_require_role_rejects_a_non_matching_role(db_session: AsyncSession) -> None:
    user = await _make_user(db_session, role=Role.AGENT)
    check = require_role(Role.ADMIN)

    with pytest.raises(HTTPException) as exc_info:
        await check(user=user)

    assert exc_info.value.status_code == 403


async def test_get_current_user_rejects_a_token_issued_before_the_last_password_change(
    db_session: AsyncSession,
) -> None:
    user = await _make_user(db_session)
    settings = get_settings()
    stale = create_access_token(
        user_id=user.id, role=user.role.value, token_version=user.token_version, settings=settings
    )
    user.token_version += 1
    await db_session.flush()

    with pytest.raises(HTTPException) as exc_info:
        await get_current_user(credentials=_bearer(stale), session=db_session, settings=settings)

    assert exc_info.value.status_code == 401


async def test_get_current_user_rejects_a_token_without_a_version_claim(db_session: AsyncSession) -> None:
    user = await _make_user(db_session)
    settings = get_settings()
    legacy = jwt.encode({"sub": str(user.id), "role": "agent"}, settings.jwt_secret, algorithm="HS256")

    with pytest.raises(HTTPException) as exc_info:
        await get_current_user(credentials=_bearer(legacy), session=db_session, settings=settings)

    assert exc_info.value.status_code == 401


@pytest.mark.parametrize(
    "claims",
    [
        {"role": "agent", "ver": 0},  # no sub
        {"sub": "not-a-number", "role": "agent", "ver": 0},
        {"sub": str(2**40), "role": "agent", "ver": 0},  # outside the id column's range
        {"sub": "1", "role": "agent"},  # no ver
    ],
)
async def test_a_validly_signed_token_with_bad_claims_is_a_401_not_a_server_error(
    db_session: AsyncSession, claims: dict[str, object]
) -> None:
    # Only someone holding the secret can sign these, but a bug in a future
    # token issuer could, and the dependency must fail closed with a 401.
    settings = get_settings()
    now = datetime.now(UTC)
    token = jwt.encode(
        {**claims, "iat": now, "exp": now + timedelta(minutes=5)}, settings.jwt_secret, algorithm="HS256"
    )

    with pytest.raises(HTTPException) as exc_info:
        await get_current_user(credentials=_bearer(token), session=db_session, settings=settings)

    assert exc_info.value.status_code == 401


def test_the_auth_dependency_module_holds_no_exception_instance() -> None:
    # An exception raised again and again keeps its traceback growing, and
    # every frame in it (bearer token included) stays alive, so each 401
    # must be a fresh object.
    shared = [name for name, value in vars(deps).items() if isinstance(value, BaseException)]

    assert shared == []


async def test_each_401_is_a_new_exception_with_its_own_short_traceback(db_session: AsyncSession) -> None:
    raised = []
    for _ in range(3):
        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(credentials=None, session=db_session, settings=get_settings())
        raised.append(exc_info.value)

    def depth(exc: BaseException) -> int:
        count, tb = 0, exc.__traceback__
        while tb is not None:
            count, tb = count + 1, tb.tb_next
        return count

    assert len({id(exc) for exc in raised}) == 3
    assert depth(raised[0]) == depth(raised[2])


async def test_a_request_without_a_token_gets_the_same_401_body_and_headers(client: AsyncClient) -> None:
    first = await client.get("/tickets")
    second = await client.get("/tickets", headers={"Authorization": "Bearer not-a-jwt"})

    for response in (first, second):
        assert response.status_code == 401
        assert response.json() == {"detail": "Not authenticated"}
        assert "www-authenticate" not in response.headers
