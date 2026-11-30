from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# The value shipped in .env.example. Long enough to pass the length check,
# so it is refused by name.
_EXAMPLE_JWT_SECRET = "changeme-generate-a-long-random-secret"  # noqa: S105 (the placeholder to refuse, not a secret)


class Settings(BaseSettings):
    """App configuration, loaded from environment variables / .env.

    Never hardcode secrets here — every field is expected to come from
    the environment (see .env.example for the shape).
    """

    # A refused value would otherwise be printed in the startup error, and
    # a JWT secret that is too short is still a real secret in the logs.
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", hide_input_in_errors=True)

    database_url: str
    test_database_url: str
    # HS256 is only as strong as its key. 32 bytes matches the hash output
    # (RFC 7518, section 3.2). Anything shorter, or the placeholder from
    # .env.example, can be brute-forced from a single captured token.
    jwt_secret: str = Field(min_length=32)
    jwt_ttl_minutes: int = 60
    password_reset_ttl_minutes: int = 30

    # Defaults point at the local Mailpit container (docker-compose.yml),
    # which accepts mail on 1025 without auth or TLS. A real provider needs
    # all of these set in the environment. 127.0.0.1 rather than
    # "localhost": on Windows, localhost tries IPv6 first, and Mailpit's
    # IPv4-only port makes each send stall ~4s before falling back.
    smtp_host: str = "127.0.0.1"
    smtp_port: int = 1025
    smtp_from: str = "ticket-service@localhost"
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_starttls: bool = False

    @field_validator("jwt_secret")
    @classmethod
    def not_the_example_placeholder(cls, value: str) -> str:
        if value == _EXAMPLE_JWT_SECRET:
            raise ValueError(
                'is still the .env.example placeholder. Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
