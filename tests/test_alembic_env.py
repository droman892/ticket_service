"""alembic/env.py reads the database URL from the app's settings."""

import ssl
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import URL, event
from sqlalchemy.engine import Engine

from alembic import command
from src import config as app_config
from src.config import Settings


def test_a_database_password_containing_a_percent_sign_reaches_alembic_intact(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Alembic stores the URL in a configparser section, where "%" starts an
    # interpolation. Unescaped, a generated password containing one would
    # stop every migration with an error that quotes part of the URL.
    # Built from parts, as a hosting platform would hand it over. The
    # password is percent-encoded in the URL, so it holds "%" either way.
    url = URL.create(
        "postgresql+asyncpg", username="app", password="pa%ss/word", host="db.invalid", database="tickets"
    ).render_as_string(hide_password=False)
    assert "%" in url
    settings = Settings(_env_file=None, jwt_secret="k" * 48, database_url=url)  # type: ignore[call-arg]
    monkeypatch.setattr(app_config, "get_settings", lambda: settings)
    config = Config("alembic.ini")

    # Offline mode writes the SQL instead of connecting, so no database is
    # needed and the host can be unreachable.
    command.upgrade(config, "head", sql=True)

    assert config.get_main_option("sqlalchemy.url") == url
    assert "CREATE TABLE users" in capsys.readouterr().out


class _StopBeforeConnecting(Exception):
    pass


def test_migrations_connect_to_a_neon_url_with_the_same_tls_settings_as_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The free deployment runs migrations against Neon, and so does an
    # admin's laptop. Without the app's translation, asyncpg would get
    # sslmode and channel_binding and refuse with a TypeError.
    neon_host = "ep-quiet-sun-a1b2c3d4.eu-central-1.aws.neon.tech"
    url = f"postgresql://app:pw@{neon_host}/neondb?sslmode=require&channel_binding=require"
    settings = Settings(_env_file=None, jwt_secret="k" * 48, database_url=url)  # type: ignore[call-arg]
    monkeypatch.setattr(app_config, "get_settings", lambda: settings)
    captured: dict[str, Any] = {}

    def capture(dialect: object, record: object, cargs: object, cparams: dict[str, Any]) -> None:
        captured.update(cparams)
        raise _StopBeforeConnecting

    # Alembic builds its own engine inside env.py, so the listener goes on
    # every engine and is removed again whatever happens.
    event.listen(Engine, "do_connect", capture)
    try:
        with pytest.raises(_StopBeforeConnecting):
            command.upgrade(Config("alembic.ini"), "head")
    finally:
        event.remove(Engine, "do_connect", capture)

    context = captured["ssl"]
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert captured["host"] == neon_host
    assert "sslmode" not in captured
    assert "channel_binding" not in captured
