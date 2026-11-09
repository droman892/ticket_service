from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """App configuration, loaded from environment variables / .env.

    Never hardcode secrets here — every field is expected to come from
    the environment (see .env.example for the shape).
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    database_url: str
    test_database_url: str
    jwt_secret: str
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


@lru_cache
def get_settings() -> Settings:
    return Settings()
