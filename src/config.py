import ssl
from functools import lru_cache
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from .core.rate_limit import parse_rate_limit


def _valid_rate_limit(value: str) -> str:
    # Checked at startup, so a typo stops the app instead of leaving a
    # route unlimited. Kept as text, and parsed again where the limiter is
    # built, because pydantic-settings would try to read a structured type
    # from the environment as JSON.
    parse_rate_limit(value)
    return value


RateLimitText = Annotated[str, AfterValidator(_valid_rate_limit)]


def _split_origins(value: str) -> list[str]:
    return [origin.strip() for origin in value.split(",") if origin.strip()]


def _valid_origins(value: str) -> str:
    """Each entry must be exactly what a browser sends in its Origin header,
    because the comparison is on the whole text. A trailing slash or a path
    would match nothing, and the mistake would only show up in a browser."""
    for origin in _split_origins(value):
        try:
            parsed = urlsplit(origin)
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"{origin!r} is not a valid address") from exc
        if parsed.scheme not in ("http", "https") or not parsed.hostname or "*" in origin:
            raise ValueError(f"{origin!r} must be one full address such as https://portal.example.com")
        if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1"):
            raise ValueError(f"{origin!r} must use https, because logins are sent from it")
        default_port = 443 if parsed.scheme == "https" else 80
        expected = f"{parsed.scheme}://{parsed.hostname}" + (f":{port}" if port and port != default_port else "")
        if origin != expected:
            raise ValueError(f"{origin!r} must be written as {expected!r}")
    return value


OriginsText = Annotated[str, AfterValidator(_valid_origins)]


def _translate_libpq_tls_options(database_url: str) -> str:
    """Rewrites libpq's TLS options into the one asyncpg understands.

    Neon's connection strings end in ?sslmode=require&channel_binding=require.
    asyncpg takes neither name, and SQLAlchemy passes every query option to
    asyncpg.connect() as a keyword, so each connection would fail with a
    TypeError. sslmode becomes asyncpg's ssl, which takes the same values.

    asyncpg cannot do channel binding (SCRAM-SHA-256-PLUS) at all. Binding
    proves the server that checked the password is the one at the other end
    of the TLS connection, which matters when the certificate is not
    checked. When the URL requires it, the mode becomes verify-full, which
    gives that assurance by verifying the certificate and host name instead.
    Neither option is ever dropped in a way that allows a plain connection.
    """
    parsed = make_url(database_url)
    query = dict(parsed.query)
    if "sslmode" not in query and "channel_binding" not in query:
        return database_url
    mode = query.pop("sslmode", None)
    binding = query.pop("channel_binding", None)
    if not isinstance(mode, str | None) or not isinstance(binding, str | None):
        raise ValueError("sets sslmode or channel_binding more than once")
    if binding == "require":
        if mode in ("disable", "allow"):
            # libpq refuses this pair too. The message names no part of
            # the URL, which holds the database password.
            raise ValueError("requires channel binding but allows a connection without TLS")
        mode = "verify-full"
    if mode is not None:
        query["ssl"] = mode
    return parsed.set(query=query).render_as_string(hide_password=False)


def database_connect_args(database_url: str) -> dict[str, Any]:
    """Driver arguments that the URL alone cannot express.

    Given ssl=verify-full or verify-ca as text, asyncpg trusts only
    ~/.postgresql/root.crt and refuses to connect without that file. The
    container's user has no home directory, so the deployed app could never
    connect. A context from the system trust store verifies the same way,
    and it holds the public root (ISRG Root X1) that Neon's certificates
    chain to. Both the app's engine and Alembic's use this.
    """
    mode = make_url(database_url).query.get("ssl")
    if mode == "verify-full":
        return {"ssl": ssl.create_default_context()}
    if mode == "verify-ca":
        context = ssl.create_default_context()
        context.check_hostname = False
        return {"ssl": context}
    return {}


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
    # Only the test suite reads this, and it refuses to start without it.
    # Empty by default, so a deployment doesn't have to name a test database.
    test_database_url: str = ""
    # HS256 is only as strong as its key. 32 bytes matches the hash output
    # (RFC 7518, section 3.2). Anything shorter, or the placeholder from
    # .env.example, can be brute-forced from a single captured token.
    jwt_secret: str = Field(min_length=32)
    jwt_ttl_minutes: int = 60
    password_reset_ttl_minutes: int = 30
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Websites whose pages may call this API from a browser, separated by
    # commas. Kept as text for the same reason as the rate limits below.
    cors_allowed_origins: OriginsText = ""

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

    # Requests allowed per window, written COUNT/WINDOW ("10/1m" is 10 a
    # minute). docs/security.md explains each key and default. The per-IP
    # limits trust whatever client address the server reports (see
    # FORWARDED_ALLOW_IPS in render.yaml). The per-account limits do not
    # depend on the address at all.
    rate_limit_login_ip: RateLimitText = "10/1m"
    # Every login from every client. About what one instance can check
    # anyway (a bcrypt check took 0.43 s on a laptop core, and Starter has
    # half a CPU), so it caps a flood of made-up usernames from forged
    # addresses without lowering what the server could actually serve.
    rate_limit_login_global: RateLimitText = "60/1m"
    rate_limit_login_username: RateLimitText = "10/15m"
    rate_limit_reset_request_ip: RateLimitText = "10/1h"
    rate_limit_reset_request_email: RateLimitText = "5/1h"
    rate_limit_reset_confirm_ip: RateLimitText = "10/15m"
    rate_limit_import_user: RateLimitText = "10/1h"
    # Per account. A person changing their own password needs a try or two,
    # and someone holding a stolen token gets 5 guesses at the current
    # password per 15 minutes, about 20 in the token's 60-minute life.
    rate_limit_change_password_user: RateLimitText = "5/15m"  # noqa: S105 (a rate limit, not a password)

    @property
    def cors_origins(self) -> list[str]:
        return _split_origins(self.cors_allowed_origins)

    @field_validator("database_url")
    @classmethod
    def use_the_async_driver(cls, value: str) -> str:
        # Managed databases (Render and Neon among them) hand out a plain
        # postgresql:// or postgres:// URL. SQLAlchemy reads that as the
        # synchronous psycopg2 driver, which is not installed and which the
        # async engine cannot use. Only those two schemes are rewritten, so
        # any other driver name still fails loudly at the first connection.
        for plain in ("postgresql://", "postgres://"):
            if value.startswith(plain):
                value = "postgresql+asyncpg://" + value.removeprefix(plain)
                break
        return _translate_libpq_tls_options(value)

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
