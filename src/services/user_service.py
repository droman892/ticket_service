from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.security import hash_password_async, verify_password_async
from ..models import Role, User
from ..repositories import user_repository
from ..schemas.user import UserCreate, UserUpdate
from .db_errors import constraint_name


class DuplicateUserError(Exception):
    """Username or email already belongs to another account. `field` is
    "username" or "email"."""

    def __init__(self, field: str) -> None:
        self.field = field


_FIELD_BY_CONSTRAINT = {"ix_users_username": "username", "ix_users_email": "email"}


def _conflicting_field(exc: IntegrityError) -> str | None:
    """The field whose unique index the write hit, or None for any other
    violation (or an unreported constraint), which isn't a duplicate."""
    constraint = constraint_name(exc)
    return _FIELD_BY_CONSTRAINT.get(constraint) if constraint is not None else None


class IncorrectPasswordError(Exception):
    pass


class LastAdminError(Exception):
    """The change would leave no active admin. There is no signup and no
    other way to create one, so user management would be locked for good."""

    def __init__(self) -> None:
        super().__init__("At least one active admin must remain")


async def set_password(user: User, password: str) -> None:
    """The only place a password changes. Bumping token_version here means
    every path (self-service, admin, reset code) revokes existing tokens,
    and a new path can't forget to."""
    user.password_hash = await hash_password_async(password)
    user.token_version += 1


async def create_user(session: AsyncSession, data: UserCreate) -> User:
    user = User(
        username=data.username,
        email=data.email,
        password_hash=await hash_password_async(data.password),
        role=data.role,
    )
    session.add(user)
    try:
        # Flushing (not just adding) is what actually sends the INSERT and
        # lets the DB's unique constraints on username and email reject a
        # duplicate — the constraint, not a pre-check, is the real
        # safeguard (a pre-check has a race between two concurrent
        # requests).
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        # Any other violation is a bug, and a 409 would hide it.
        if (field := _conflicting_field(exc)) is None:
            raise
        raise DuplicateUserError(field) from exc

    await session.commit()
    await session.refresh(user)
    return user


async def _ensure_an_admin_remains(session: AsyncSession, user: User, data: UserUpdate) -> None:
    if data.is_active is not False and data.role in (None, Role.ADMIN):
        # A promotion, reactivation or no-op can only add admins, whatever
        # the target's current state, so it needs no admin locks.
        return
    # Lock order matters: every role or activation change takes the admin
    # locks first (always in id order), then the target row, so two such
    # updates can never each hold a lock the other is waiting for.
    admin_ids = await user_repository.lock_active_admin_ids(session)
    # The router loaded `user` before any lock, so its role and is_active
    # may be stale. If a concurrent request made this user an admin after
    # that read, a stale "agent" would skip the check below and could
    # deactivate the last admin. Re-reading under a row lock decides on the
    # committed state, which cannot change until this transaction ends.
    await session.refresh(user, with_for_update=True)

    removes_admin = (
        user.role is Role.ADMIN
        and user.is_active
        and ((data.role is not None and data.role is not Role.ADMIN) or data.is_active is False)
    )
    if removes_admin and not [admin_id for admin_id in admin_ids if admin_id != user.id]:
        raise LastAdminError()


async def update_user(session: AsyncSession, user: User, data: UserUpdate) -> User:
    # Checked before any field is applied, so a refused update changes nothing.
    await _ensure_an_admin_remains(session, user, data)

    if data.email is not None:
        user.email = data.email
    if data.role is not None:
        user.role = data.role
    if data.is_active is not None:
        user.is_active = data.is_active
    if data.password is not None:
        await set_password(user, data.password)

    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        if (field := _conflicting_field(exc)) is None:
            raise
        raise DuplicateUserError(field) from exc

    await session.commit()
    await session.refresh(user)
    return user


async def change_own_password(session: AsyncSession, user: User, current_password: str, new_password: str) -> None:
    if not await verify_password_async(current_password, user.password_hash):
        raise IncorrectPasswordError()

    await set_password(user, new_password)
    await session.commit()
