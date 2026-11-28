"""Configuration that would run, but insecurely.

A short or placeholder JWT secret can be brute-forced offline from any one
token, and anyone who finds it can sign an admin token. The app should
refuse to start with one rather than run quietly with a forgeable secret.
"""

import pytest
from pydantic import ValidationError

from src.config import Settings

_REQUIRED = {"database_url": "postgresql+asyncpg://u:p@127.0.0.1/db", "test_database_url": "postgresql+asyncpg://u:p@127.0.0.1/t"}


@pytest.mark.parametrize("secret", ["", "changeme", "x" * 31, "changeme-generate-a-long-random-secret"])
def test_a_short_or_placeholder_jwt_secret_is_refused_at_startup(secret: str) -> None:
    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None, jwt_secret=secret, **_REQUIRED)  # type: ignore[call-arg]

    assert exc_info.value.errors()[0]["loc"] == ("jwt_secret",)


def test_a_long_random_jwt_secret_is_accepted() -> None:
    settings = Settings(_env_file=None, jwt_secret="k" * 16 + "9f3a" * 8, **_REQUIRED)  # type: ignore[call-arg]

    assert len(settings.jwt_secret) == 48
