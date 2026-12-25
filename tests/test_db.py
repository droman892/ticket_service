"""The application's database engine (src/db.py)."""

import ssl
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.config import Settings, get_settings
from src.db import engine, make_engine

# The shape of the connection string Neon's dashboard hands out. The host is
# made up, and the tests stop before any connection is attempted.
_NEON_HOST = "ep-quiet-sun-a1b2c3d4.eu-central-1.aws.neon.tech"
_NEON_URL = f"postgresql://app:pw@{_NEON_HOST}/neondb?sslmode=require&channel_binding=require"


class _StopBeforeConnecting(Exception):
    pass


async def _driver_arguments(url: str) -> dict[str, Any]:
    """What the engine would pass to asyncpg.connect() for this URL, after
    every SQLAlchemy and app-level translation, without opening a socket."""
    database_url = Settings(_env_file=None, jwt_secret="k" * 48, database_url=url).database_url  # type: ignore[call-arg]
    candidate = make_engine(database_url)
    captured: dict[str, Any] = {}

    @event.listens_for(candidate.sync_engine, "do_connect")
    def capture(dialect: object, record: object, cargs: object, cparams: dict[str, Any]) -> None:
        captured.update(cparams)
        raise _StopBeforeConnecting

    with pytest.raises(_StopBeforeConnecting):
        async with candidate.connect():
            pass  # pragma: no cover (never reached)
    await candidate.dispose()
    return captured


def test_the_engine_hides_bound_parameters_from_database_errors() -> None:
    # Without it, a failed statement's error message (which reaches the
    # logs) lists its bound values, and those include password hashes and
    # reset-code hashes. SQLAlchemy's default is to show them.
    assert engine.sync_engine.hide_parameters is True


async def test_a_neon_url_connects_only_over_tls_with_a_verified_certificate() -> None:
    arguments = await _driver_arguments(_NEON_URL)

    # A context from the system trust store, not asyncpg's "verify-full"
    # string, which looks for ~/.postgresql/root.crt and fails without it
    # (the container user has no home directory).
    context = arguments["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert arguments["host"] == _NEON_HOST
    assert "sslmode" not in arguments
    assert "channel_binding" not in arguments


async def test_sslmode_require_reaches_the_driver_as_its_own_ssl_mode() -> None:
    arguments = await _driver_arguments(f"postgresql://app:pw@{_NEON_HOST}/neondb?sslmode=require")

    # asyncpg's "require" encrypts and refuses a plain connection, like
    # libpq's, but does not check the certificate.
    assert arguments["ssl"] == "require"
    assert "sslmode" not in arguments


async def test_a_render_postgres_url_passes_no_ssl_argument() -> None:
    arguments = await _driver_arguments("postgresql://ticket_service:pw@dpg-abc123-a:5432/ticket_service")

    assert "ssl" not in arguments
    assert arguments["host"] == "dpg-abc123-a"


async def test_the_pool_replaces_a_connection_the_server_has_closed() -> None:
    # Neon suspends an idle database and closes its connections. The pool
    # still holds them, and without a check on checkout the next request
    # would fail with a 500 on a dead connection. Terminating the backend
    # from another session reproduces that on the local database.
    url = get_settings().test_database_url
    pooled = make_engine(url)
    admin = create_async_engine(url, poolclass=NullPool)
    try:
        async with pooled.connect() as connection:
            first_pid = (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()

        async with admin.connect() as connection:
            # The timeout makes the call wait until the backend has exited.
            await connection.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": first_pid})

        async with pooled.connect() as connection:
            second_pid = (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()

        assert second_pid != first_pid
    finally:
        await pooled.dispose()
        await admin.dispose()
