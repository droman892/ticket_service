from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, AsyncSessionTransaction

from ..core.security import hash_password_async, verify_password_async
from ..models import Role, User
from ..repositories import password_reset_token_repository, user_repository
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


class CredentialsRevokedError(Exception):
    """The account changed while the request ran, in a way that stops the
    caller's token from being accepted. A password change revokes it, and a
    deactivation refuses it while the account stays inactive. The request
    is answered as get_current_user would now answer it."""


class LastAdminError(Exception):
    """The change would leave no active admin. There is no signup and no
    other way to create one, so user management would be locked for good."""

    def __init__(self) -> None:
        super().__init__("At least one active admin must remain")


def apply_password_hash(user: User, password_hash: str) -> None:
    """The only place a password changes. Bumping token_version here means
    every path (self-service, admin, reset code) revokes existing tokens,
    and a new path can't forget to. It takes a finished hash so a caller
    can run the slow hashing before it takes any lock."""
    user.password_hash = password_hash
    # Incremented in SQL, not in Python. Two changes that both loaded the
    # user at version N would otherwise both write N + 1, and a token issued
    # between them would survive the second change. The database applies
    # each increment to the latest committed value instead. Until the next
    # flush the attribute holds that SQL expression, not a number, so read
    # it only after a flush or commit. The flush reloads it because the
    # User mapper sets eager_defaults and the column has a server default.
    user.token_version = User.token_version + 1


async def _flush(session: AsyncSession) -> None:
    """Flush pending changes. A duplicate username or email becomes
    DuplicateUserError, any other violation is re-raised, and both roll
    back first, so every flush of a user change fails the same way."""
    try:
        # Flushing (not just adding) is what actually sends the INSERT or
        # UPDATE and lets the DB's unique constraints on username and email
        # reject a duplicate. The constraint, not a pre-check, is the real
        # safeguard (a pre-check has a race between two concurrent
        # requests).
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        # Any other violation is a bug, and a 409 would hide it.
        if (field := _conflicting_field(exc)) is None:
            raise
        raise DuplicateUserError(field) from exc


async def create_user(session: AsyncSession, data: UserCreate) -> User:
    user = User(
        username=data.username,
        email=data.email,
        password_hash=await hash_password_async(data.password),
        role=data.role,
    )
    session.add(user)
    await _flush(session)

    await session.commit()
    await session.refresh(user)
    return user


async def _ensure_an_admin_remains(session: AsyncSession, user: User, data: UserUpdate, changes_email: bool) -> None:
    if data.is_active is not False and data.role in (None, Role.ADMIN):
        # A promotion, reactivation or no-op can only add admins, whatever
        # the target's current state, so it needs no admin locks.
        return
    # The router loaded `user` before any lock, so its role and is_active
    # may be stale. If a concurrent request made this user an admin after
    # that read, a stale "agent" would skip the check below and could
    # deactivate the last admin. Re-reading under a row lock decides on the
    # latest committed state, which cannot change until this transaction
    # ends. The lock mode is the one this update's own UPDATE will need, so
    # the UPDATE never has to strengthen it later. FOR NO KEY UPDATE covers
    # role and is_active and still lets other transactions insert rows that
    # reference this user (a ticket decision's foreign key check holds a key
    # share lock on the user). email has a unique index, which PostgreSQL
    # treats as a key, so changing it (changes_email, decided by update_user
    # on the locked row) needs FOR UPDATE, and that waits for
    # every key share holder. Taking the weaker lock here would move that
    # wait into the UPDATE, after the removal lock below, where its holder
    # must not wait on any row lock. The refresh expires the target's
    # unflushed changes before its own autoflush, so flush first or they
    # would be silently discarded. That flush can hit a unique index like
    # update_user's own, so it fails the same way.
    await _flush(session)
    lock_mode: dict[str, bool] | bool = True if changes_email else {"key_share": True}
    await session.refresh(user, with_for_update=lock_mode)

    removes_admin = (
        user.role is Role.ADMIN
        and user.is_active
        and ((data.role is not None and data.role is not Role.ADMIN) or data.is_active is False)
    )
    if not removes_admin:
        # An agent edit holds just its own row and never waits on admins.
        return
    # Why this can't deadlock: without the removal lock, every update_user
    # holds at most one user row. Whoever holds the removal lock already
    # holds its target row in the mode its UPDATE needs, takes no further
    # row locks and never waits on another removal. Its UPDATE may still
    # wait on a unique index check against an uncommitted row with the
    # same email, such as a concurrent user creation's. That transaction
    # never takes the removal lock, so it never waits for this one, and
    # the holder can always finish and release both. Taking the removal
    # lock before the target would break that, because the holder would
    # then wait on a row another removal holds while that one waits for
    # the lock.
    await user_repository.lock_admin_removals(session)
    # This relies on READ COMMITTED. The count is a new statement, so it
    # gets a new snapshot and sees every removal that committed while this
    # transaction waited for the lock. Under REPEATABLE READ it would count
    # admins from before the wait.
    if await user_repository.count_active_admins_other_than(session, user.id) == 0:
        raise LastAdminError()


async def update_user(session: AsyncSession, user: User, data: UserUpdate) -> User:
    # Hashed before the admin check, because that check may take the admin
    # removal lock, and a deliberately slow hash under it would make every
    # other admin removal wait. Applied after it with the other fields.
    password_hash = await hash_password_async(data.password) if data.password is not None else None

    cancellation: AsyncSessionTransaction | None = None
    changes_email = False
    if data.email is not None or password_hash is not None or data.is_active is False:
        # A reset code already emailed must stop working when the address
        # it went to is replaced, when an admin sets the password or when
        # the account is deactivated, because the old inbox may be the very
        # thing that was compromised. A deactivation that left the code
        # alone would let it work again after a reactivation. The codes
        # are cancelled here, before the admin check, because that check
        # may take the admin removal lock, whose holder must take no
        # further row locks. The user row comes first, as on every path
        # that locks this account's codes, in the mode this update's own
        # UPDATE needs (see _ensure_an_admin_remains), which is FOR UPDATE
        # only for an email change and FOR NO KEY UPDATE for a password or
        # activation change, since neither is a key column.
        #
        # Before the user row, this takes the per-account lock that reset
        # requests take. A request's KEY SHARE does not wait for a password
        # change or a deactivation, so without it a request could store a
        # code this change never sees and commit it first. A request that
        # waits here sees the committed change afterwards and issues no
        # code to a deactivated account or a replaced address. The lock
        # comes first because a request holds it while it waits for KEY
        # SHARE, which an email change's FOR UPDATE blocks. The full order
        # is the reset request lock, the user row, the codes in id order and
        # then the admin removal lock. It is taken whenever an email is
        # given, even an unchanged one, because only the locked row can
        # tell whether it really changes.
        #
        # Autoflush is off because it would write the caller's pending
        # changes first. That would lock the user row before this lock, and
        # a constraint violation would skip _flush's rollback and mapping.
        with session.no_autoflush:
            await password_reset_token_repository.lock_reset_requests(session, user.id)
        # FOR UPDATE only when the email differs from the copy the caller
        # loaded, so an unchanged address does not wait for every insert
        # that references this user. The locked row decides, and if another
        # change replaced the address in between, the lock is strengthened
        # here, still before the admin removal lock.
        might_change_email = data.email is not None and data.email != user.email
        # Flushed first because the refresh discards unflushed changes.
        await _flush(session)
        await session.refresh(user, with_for_update=True if might_change_email else {"key_share": True})
        changes_email = data.email is not None and data.email != user.email
        if changes_email and not might_change_email:
            await session.refresh(user, with_for_update=True)
        deactivates = data.is_active is False and user.is_active
        if password_hash is not None or changes_email or deactivates:
            # Inside a savepoint, so a refusal below can undo exactly this.
            cancellation = await session.begin_nested()
            await password_reset_token_repository.cancel_unused(session, user.id, datetime.now(UTC))

    # Checked before any field is applied, so a refused update changes
    # nothing. The codes are already cancelled by then, so a refusal rolls
    # that back too. Only the savepoint is rolled back, not the caller's
    # whole transaction, so this update undoes nothing but its own work.
    try:
        await _ensure_an_admin_remains(session, user, data, changes_email)
    except LastAdminError:
        if cancellation is not None:
            await cancellation.rollback()
        raise
    if cancellation is not None:
        await cancellation.commit()

    if data.email is not None:
        user.email = data.email
    if data.role is not None:
        user.role = data.role
    if data.is_active is not None:
        user.is_active = data.is_active
    if password_hash is not None:
        apply_password_hash(user, password_hash)

    await _flush(session)

    await session.commit()
    await session.refresh(user)
    return user


async def change_own_password(session: AsyncSession, user: User, current_password: str, new_password: str) -> None:
    # Both slow hashing steps run before any lock is taken, against the
    # copy of the user loaded when the request began.
    verified_hash = user.password_hash
    verified_version = user.token_version

    def unchanged_since_loaded(current: User | None) -> bool:
        return (
            current is not None
            and current.is_active
            and current.token_version == verified_version
            and current.password_hash == verified_hash
        )

    if not await verify_password_async(current_password, verified_hash):
        # The password was checked against the request-start copy. If the
        # account has changed since, the caller may have sent the password
        # that is current now, so "incorrect" would be the wrong answer.
        if not unchanged_since_loaded(await user_repository.get_by_id_fresh(session, user.id)):
            raise CredentialsRevokedError()
        raise IncorrectPasswordError()
    new_hash = await hash_password_async(new_password)

    # A reset, an admin change or a deactivation may have committed while
    # the hashes ran. Writing over a reset would let someone who knows the
    # old password take back an account its owner has just reset. So the
    # row is re-read and locked until the commit, and the change goes ahead
    # only if the caller's token is still accepted against it and the
    # password it verified is still the stored one. A change that arrives
    # after this point waits for the commit and then applies on top.
    locked = await user_repository.get_by_id_for_no_key_update(session, user.id)
    if locked is None or not unchanged_since_loaded(locked):
        await session.rollback()
        raise CredentialsRevokedError()

    # Unused reset codes are deliberately left alone. Cancelling them would
    # let whoever knows the old password keep changing it and stop the
    # owner from ever completing a reset. It would protect nothing either
    # because whoever controls the inbox can request a new code anyway.
    apply_password_hash(locked, new_hash)
    await session.commit()
