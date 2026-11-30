from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import Role, User
from ..repositories import user_repository
from ..schemas.common import DbIdPath
from ..schemas.errors import FieldConflict
from ..schemas.user import UserCreate, UserResponse, UserUpdate
from ..services.user_service import (
    DuplicateUserError,
    LastAdminError,
    create_user,
    update_user,
)
from .deps import require_role
from .errors import CONFLICT_RESPONSE, ConflictError

router = APIRouter(prefix="/users", tags=["users"], dependencies=[Depends(require_role(Role.ADMIN))])


def _conflict(exc: DuplicateUserError, body: BaseModel) -> ConflictError:
    # Names the clashing field and echoes the caller's own value, but never
    # identifies the existing account (no existing_id), even to an admin.
    value = getattr(body, exc.field, None) if exc.field else None
    if exc.field is None or value is None:
        return ConflictError("Username or email already exists", [])
    return ConflictError(f"{exc.field} already exists", [FieldConflict(field=exc.field, value=str(value))])


@router.post("", response_model=UserResponse, status_code=status.HTTP_201_CREATED, responses=CONFLICT_RESPONSE)
async def create(body: UserCreate, session: AsyncSession = Depends(get_session)) -> User:
    try:
        return await create_user(session, body)
    except DuplicateUserError as exc:
        raise _conflict(exc, body) from None


@router.get("", response_model=list[UserResponse])
async def list_users(session: AsyncSession = Depends(get_session)) -> list[User]:
    return await user_repository.list_all(session)


@router.patch("/{user_id}", response_model=UserResponse, responses=CONFLICT_RESPONSE)
async def update(user_id: DbIdPath, body: UserUpdate, session: AsyncSession = Depends(get_session)) -> User:
    user = await user_repository.get_by_id(session, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    try:
        return await update_user(session, user, body)
    except DuplicateUserError as exc:
        raise _conflict(exc, body) from None
    except LastAdminError as exc:
        raise ConflictError(str(exc), []) from None
