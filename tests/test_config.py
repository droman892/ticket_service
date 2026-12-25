"""Configuration that would run, but insecurely.

A short or placeholder JWT secret can be brute-forced offline from any one
token, and anyone who finds it can sign an admin token. The app should
refuse to start with one rather than run quietly with a forgeable secret.
"""

import secrets

import pytest
from pydantic import ValidationError
from sqlalchemy import URL

from src.config import Settings

_REQUIRED = {
    "database_url": "postgresql+asyncpg://u:p@127.0.0.1/db",
    "test_database_url": "postgresql+asyncpg://u:p@127.0.0.1/t",
}


@pytest.mark.parametrize("secret", ["", "changeme", "x" * 31, "changeme-generate-a-long-random-secret"])
def test_a_short_or_placeholder_jwt_secret_is_refused_at_startup(secret: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, jwt_secret=secret, **_REQUIRED)  # type: ignore[call-arg]

    assert exc_info.value.errors()[0]["loc"] == ("jwt_secret",)


def test_a_long_random_jwt_secret_is_accepted() -> None:
    settings = Settings(_env_file=None, jwt_secret="k" * 16 + "9f3a" * 8, **_REQUIRED)  # type: ignore[call-arg]

    assert len(settings.jwt_secret) == 48


def test_a_refused_jwt_secret_is_not_printed_in_the_startup_error() -> None:
    # The error lands in startup and CI logs, and a real secret that is
    # merely too short is still a secret.
    # Generated at run time, so the test proves no value leaks rather than
    # one hand-picked string. 16 bytes encode to 22 characters, under the
    # 32 minimum.
    secret = secrets.token_urlsafe(16)

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, jwt_secret=secret, **_REQUIRED)  # type: ignore[call-arg]

    assert secret not in str(exc_info.value)
    assert "jwt_secret" in str(exc_info.value)


def test_a_missing_setting_does_not_print_the_other_settings_in_the_startup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A missing field's error carries every value that was supplied, so an
    # unset DATABASE_URL would otherwise print the JWT secret and the test
    # database password together. CI sets the variable, so it is removed
    # here to make the field really missing.
    monkeypatch.delenv("DATABASE_URL", raising=False)
    jwt_secret = secrets.token_urlsafe(48)
    db_password = secrets.token_urlsafe(16)
    test_database_url = URL.create(
        "postgresql+asyncpg", username="app", password=db_password, host="127.0.0.1", database="db"
    ).render_as_string(hide_password=False)

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, jwt_secret=jwt_secret, test_database_url=test_database_url)  # type: ignore[call-arg]

    # Pydantic shortens a long input by cutting out its middle, so the
    # printed error can hold the end of a secret without the whole of it.
    # Checking every 8-character slice catches that partial leak.
    message = str(exc_info.value)
    for credential in (jwt_secret, db_password):
        slices = {credential[i : i + 8] for i in range(len(credential) - 7)}
        assert not [part for part in slices if part in message]
    assert "database_url" in message


def test_the_app_starts_without_a_test_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    # A deployed container has no test database and shouldn't need to name one.
    # CI sets the variable, so it is removed here to make it really missing.
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    settings = Settings(_env_file=None, jwt_secret="k" * 48, database_url="postgresql+asyncpg://u:p@db/app")  # type: ignore[call-arg]

    assert settings.test_database_url == ""


@pytest.mark.parametrize(
    "given",
    [
        "postgresql://app:pw@db.internal:5432/tickets",
        "postgres://app:pw@db.internal:5432/tickets",
        "postgresql+asyncpg://app:pw@db.internal:5432/tickets",
    ],
)
def test_a_plain_postgres_database_url_is_switched_to_the_async_driver(given: str) -> None:
    # Hosting platforms hand out a plain postgresql:// (or older postgres://)
    # URL. Used as is, SQLAlchemy picks the synchronous psycopg2 driver,
    # which is not installed, and the async engine refuses it anyway.
    settings = Settings(_env_file=None, jwt_secret="k" * 48, database_url=given)  # type: ignore[call-arg]

    assert settings.database_url == "postgresql+asyncpg://app:pw@db.internal:5432/tickets"


def test_a_database_url_for_another_driver_is_left_alone() -> None:
    # Only the two plain schemes are rewritten. Anything else is passed on
    # unchanged, so a mistake still fails loudly at the first connection.
    given = "postgresql+psycopg://app:pw@db.internal:5432/tickets"

    settings = Settings(_env_file=None, jwt_secret="k" * 48, database_url=given)  # type: ignore[call-arg]

    assert settings.database_url == given


def test_settings_load_from_environment_variables_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    # A deployed container has no settings file. Every value must come from
    # the process environment, the way a hosting platform injects it.
    monkeypatch.setenv("DATABASE_URL", "postgresql://app:pw@db.internal:5432/tickets")
    monkeypatch.setenv("JWT_SECRET", "k" * 48)
    monkeypatch.setenv("SMTP_STARTTLS", "true")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.database_url == "postgresql+asyncpg://app:pw@db.internal:5432/tickets"
    assert settings.smtp_starttls is True


def test_rate_limits_are_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RATE_LIMIT_LOGIN_USERNAME", "3/30m")

    settings = Settings(_env_file=None, jwt_secret="k" * 48, **_REQUIRED)  # type: ignore[call-arg]

    assert settings.rate_limit_login_username == "3/30m"


@pytest.mark.parametrize("value", ["10", "10 per minute", "0/1m", "10/1d"])
def test_a_malformed_rate_limit_is_refused_at_startup(value: str) -> None:
    # A typo must stop the app, not silently leave a route unlimited.
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, jwt_secret="k" * 48, rate_limit_login_ip=value, **_REQUIRED)  # type: ignore[call-arg]

    assert exc_info.value.errors()[0]["loc"] == ("rate_limit_login_ip",)


# The shape of the connection string Neon's dashboard hands out. The host is
# made up, and nothing here connects.
_NEON_HOST = "ep-quiet-sun-a1b2c3d4.eu-central-1.aws.neon.tech"
_NEON_URL = f"postgresql://app:pw@{_NEON_HOST}/neondb?sslmode=require&channel_binding=require"


def _database_url(given: str) -> str:
    return Settings(_env_file=None, jwt_secret="k" * 48, database_url=given).database_url  # type: ignore[call-arg]


def test_a_pasted_neon_url_requires_a_verified_tls_connection() -> None:
    # asyncpg has no sslmode or channel_binding parameter, and passing
    # either one stops every connection with a TypeError. asyncpg cannot
    # bind the channel either, so the URL asks for what channel binding
    # was there to guarantee: TLS to a server whose certificate and host
    # name are verified.
    assert _database_url(_NEON_URL) == f"postgresql+asyncpg://app:pw@{_NEON_HOST}/neondb?ssl=verify-full"


@pytest.mark.parametrize("mode", ["require", "verify-ca", "verify-full", "prefer", "disable"])
def test_an_sslmode_is_kept_under_the_name_asyncpg_reads(mode: str) -> None:
    given = f"postgresql://app:pw@{_NEON_HOST}/neondb?sslmode={mode}"

    assert _database_url(given) == f"postgresql+asyncpg://app:pw@{_NEON_HOST}/neondb?ssl={mode}"


@pytest.mark.parametrize("binding", ["prefer", "disable"])
def test_an_optional_channel_binding_is_dropped_and_the_sslmode_kept(binding: str) -> None:
    # With prefer, libpq also connects without binding when it cannot bind,
    # so dropping it changes nothing asyncpg could have done.
    given = f"postgresql://app:pw@{_NEON_HOST}/neondb?sslmode=require&channel_binding={binding}"

    assert _database_url(given) == f"postgresql+asyncpg://app:pw@{_NEON_HOST}/neondb?ssl=require"


@pytest.mark.parametrize("sslmode", ["disable", "allow"])
def test_required_channel_binding_without_tls_is_refused_at_startup(sslmode: str) -> None:
    # libpq refuses this combination too. Quietly connecting without TLS
    # would be the opposite of what the URL asked for.
    # A password too short to trip the repository's secret scan, and too
    # unusual to appear in an error message by chance.
    given = f"postgresql://app:xq7zk@{_NEON_HOST}/neondb?sslmode={sslmode}&channel_binding=require"

    with pytest.raises(ValidationError) as exc_info:
        _database_url(given)

    assert exc_info.value.errors()[0]["loc"] == ("database_url",)
    assert "xq7zk" not in str(exc_info.value)
    assert _NEON_HOST not in str(exc_info.value)


def test_other_query_parameters_survive_the_rewrite() -> None:
    given = f"postgresql://app:pw@{_NEON_HOST}/neondb?sslmode=require&application_name=tickets"

    expected = f"postgresql+asyncpg://app:pw@{_NEON_HOST}/neondb?application_name=tickets&ssl=require"

    assert _database_url(given) == expected


def test_a_render_postgres_url_only_changes_its_scheme() -> None:
    # Render's private-network URL has no query string. asyncpg's default
    # (try TLS, fall back to plain) applies, as before.
    given = "postgresql://ticket_service:pw@dpg-abc123-a:5432/ticket_service"

    assert _database_url(given) == "postgresql+asyncpg://ticket_service:pw@dpg-abc123-a:5432/ticket_service"
