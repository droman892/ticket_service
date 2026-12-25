"""Rate limits for the routes that can guess credentials or send email, and
for the CSV import (FR28).

Routes call `enforce` before any password hashing or database work, so a
limited request costs almost nothing. The login and reset limits are keyed
only on what the client sent (its address, the submitted username or
email), never on whether that account exists, so a 429 says nothing about
which accounts are real, and it comes back just as fast either way.

The client address is `request.client`, which the server sets. The app
never reads X-Forwarded-For itself. Behind a proxy, Uvicorn's
`--forwarded-allow-ips` decides whether the header replaces the connection
address (docs/security.md, "Client address behind Render's proxy").
"""

import ipaddress
import time
from dataclasses import dataclass, fields

from fastapi import HTTPException, Request, status

from ..config import Settings
from ..core.rate_limit import Clock, FixedWindowLimiter, parse_rate_limit

TOO_MANY_REQUESTS_DETAIL = "Too many requests. Try again later."

# Passed to a route's `responses=` so /docs lists the 429.
RATE_LIMITED_RESPONSE: dict[int | str, dict[str, object]] = {
    429: {"description": "Too many requests. The Retry-After header gives the seconds to wait."}
}


@dataclass(frozen=True)
class RateLimits:
    """One limiter per setting, named after it without the prefix."""

    login_ip: FixedWindowLimiter
    # One key for every login, so it holds whatever address or username a
    # client sends.
    login_global: FixedWindowLimiter
    login_username: FixedWindowLimiter
    reset_request_ip: FixedWindowLimiter
    reset_request_email: FixedWindowLimiter
    reset_confirm_ip: FixedWindowLimiter
    import_user: FixedWindowLimiter
    change_password_user: FixedWindowLimiter

    @classmethod
    def from_settings(cls, settings: Settings, clock: Clock = time.monotonic) -> "RateLimits":
        return cls(
            **{
                field.name: FixedWindowLimiter(
                    parse_rate_limit(getattr(settings, f"rate_limit_{field.name}")), clock=clock
                )
                for field in fields(cls)
            }
        )


def get_rate_limits(request: Request) -> RateLimits:
    """FastAPI dependency. The limiters are built once at import in
    src/main.py and kept on the app, so every request shares the counts."""
    limits = request.app.state.rate_limits
    assert isinstance(limits, RateLimits)  # noqa: S101 (narrows the type for mypy because app.state is untyped)
    return limits


GLOBAL_KEY = "all"


def client_ip(request: Request) -> str:
    return address_key(request.client.host if request.client is not None else None)


def address_key(host: str | None) -> str:
    """The key a client address is counted under. An IPv4 address counts as
    itself. An IPv6 address counts as its /64 prefix, because one
    subscriber is usually given a whole /64 and could otherwise use a new
    address for every request. An IPv4 address written in IPv6 form counts
    as the IPv4 address. Anything that is not an address is used as it is.
    No client happens only under a server that doesn't report one. Those
    requests share one count, which fails safe."""
    if host is None:
        return "unknown"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        # The zone ("%eth0") names a local interface, not part of the prefix.
        bare = ipaddress.IPv6Address(address.packed)
        return str(ipaddress.IPv6Network((bare, 64), strict=False))
    return host


def enforce(limiter: FixedWindowLimiter, key: str) -> None:
    """Count this request against the key, or refuse it with a 429. The
    body is the same fixed message for every limit, so it never echoes the
    key."""
    retry_after = limiter.hit(key)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=TOO_MANY_REQUESTS_DETAIL,
            headers={"Retry-After": str(retry_after)},
        )
