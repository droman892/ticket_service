"""Command-line tasks that can't go through the API.

    python -m src.cli create-admin --username admin --email admin@example.com

Every user-management endpoint needs an admin, so the first one has to be
created outside the API. This runs the same validation and password hashing
as `POST /users` and skips only the HTTP-layer admin check.

The password is read from the ADMIN_PASSWORD environment variable when it is
set, so a deployment script or container can run this without a terminal.
Otherwise it is prompted for twice without echoing. It is never accepted as
a command-line argument, because arguments are visible to other users in
the process list and are saved in shell history.
"""

import argparse
import asyncio
import getpass
import os
import sys
from collections.abc import Callable, Sequence

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from .models import Role
from .schemas.user import UserCreate
from .services.user_service import DuplicateUserError, create_user

PASSWORD_ENV = "ADMIN_PASSWORD"  # noqa: S105 (the variable's name, not a password)


class CliError(Exception):
    """A failure to report to the operator as one line, with exit code 1."""


def _read_password(prompt: Callable[[str], str]) -> str:
    from_env = os.environ.get(PASSWORD_ENV)
    if from_env:
        return from_env
    password = prompt("New admin password (8+ characters): ")
    if prompt("Repeat the password: ") != password:
        raise CliError("The passwords do not match. Nothing was created.")
    return password


async def create_admin(
    session_factory: async_sessionmaker[AsyncSession], username: str, email: str, password: str
) -> str:
    try:
        data = UserCreate(username=username, email=email, password=password, role=Role.ADMIN)
    except ValidationError as exc:
        # Field names and messages only. Pydantic's own text would echo
        # the rejected input, which can be the password.
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
        raise CliError(f"Invalid input. {problems}") from None
    async with session_factory() as session:
        try:
            user = await create_user(session, data)
        except DuplicateUserError as exc:
            raise CliError(f"{exc.field or 'username or email'} is already in use. Nothing was created.") from None
    return f"Created admin {user.username} (id {user.id})."


async def _create_admin_and_dispose(
    session_factory: async_sessionmaker[AsyncSession], username: str, email: str, password: str
) -> str:
    try:
        return await create_admin(session_factory, username, email, password)
    finally:
        # The pool's connections belong to this event loop, which closes
        # when the command returns. Closing them here, inside the loop,
        # keeps them from being closed later on a loop that is gone.
        engine = session_factory.kw.get("bind")
        if isinstance(engine, AsyncEngine):
            await engine.dispose()


def main(
    argv: Sequence[str] | None = None,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    prompt: Callable[[str], str] = getpass.getpass,
) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.cli", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    admin = commands.add_parser("create-admin", help="create an admin account")
    admin.add_argument("--username", required=True)
    admin.add_argument("--email", required=True)
    args = parser.parse_args(argv)

    if session_factory is None:
        # Imported here so --help works without a database configured.
        from .db import async_session_factory

        session_factory = async_session_factory
    try:
        password = _read_password(prompt)
        message = asyncio.run(_create_admin_and_dispose(session_factory, args.username, args.email, password))
    except CliError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    sys.stdout.write(f"{message}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
