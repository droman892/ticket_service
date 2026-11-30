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
    # unset TEST_DATABASE_URL would otherwise print the JWT secret and the
    # database password together. CI sets the variable, so it is removed
    # here to make the field really missing.
    monkeypatch.delenv("TEST_DATABASE_URL", raising=False)
    jwt_secret = secrets.token_urlsafe(48)
    db_password = secrets.token_urlsafe(16)
    database_url = URL.create(
        "postgresql+asyncpg", username="app", password=db_password, host="127.0.0.1", database="db"
    ).render_as_string(hide_password=False)

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, jwt_secret=jwt_secret, database_url=database_url)  # type: ignore[call-arg]

    # Pydantic shortens a long input by cutting out its middle, so the
    # printed error can hold the end of a secret without the whole of it.
    # Checking every 8-character slice catches that partial leak.
    message = str(exc_info.value)
    for credential in (jwt_secret, db_password):
        slices = {credential[i : i + 8] for i in range(len(credential) - 7)}
        assert not [part for part in slices if part in message]
    assert "test_database_url" in message
