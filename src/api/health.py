"""Unauthenticated liveness and database check for container healthchecks
and uptime monitors.

The check goes through the request's `get_session` dependency rather than
the engine directly. It then uses the same connection pool as every other
route, so a pool that is exhausted or misconfigured shows up here too, and
the tests can point it at the test database the same way they do for every
other route. On success the session hands its pooled connection back
straight after the probe, and on failure the session is closed when the
request ends, so a monitor polling every few seconds never keeps a
connection checked out.
"""

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Depends, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session

logger = logging.getLogger(__name__)

# Short enough that a monitor with a typical 5 s timeout gets a 503 from us
# instead of timing out itself, and long enough to ride out a brief pause.
HEALTH_CHECK_TIMEOUT_SECONDS = 2.0

# The cheapest statement that still needs a working connection and a server
# that answers queries.
HEALTH_PROBE = text("SELECT 1")

UNAVAILABLE_DETAIL = "Database check failed"


class HealthResponse(BaseModel):
    status: Literal["ok"]


class HealthUnavailableResponse(BaseModel):
    """Keeps `status` so a monitor can read one field either way, and adds
    the `detail` every error response in this API carries. Neither says why
    the check failed, because this endpoint is public and the reason
    (hostname, driver message, server version) is for the logs."""

    status: Literal["unavailable"]
    detail: str


router = APIRouter(tags=["health"])

# Monitors and proxies must never be served a cached answer.
_NO_STORE = {"Cache-Control": "no-store"}


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": HealthUnavailableResponse}},
)
async def health(response: Response, session: AsyncSession = Depends(get_session)) -> HealthResponse | JSONResponse:
    try:
        # The timeout also covers connecting, because the session opens its
        # connection lazily on the first execute. Without it an unreachable
        # host would hold the request for the driver's own connect timeout.
        async with asyncio.timeout(HEALTH_CHECK_TIMEOUT_SECONDS):
            await session.execute(HEALTH_PROBE)
            # Ends the transaction the probe opened, which returns the
            # connection to the pool now rather than when the request ends.
            await session.rollback()
    except Exception as exc:
        # Any failure of the probe means the database is unavailable. A
        # narrower list misses driver errors raised while connecting (a
        # missing database, a refused login, too many connections), which
        # SQLAlchemy does not wrap and which would otherwise surface as a
        # 500 with a traceback naming the user or database. CancelledError
        # is a BaseException, so a cancelled request still propagates.
        # Only the exception type is logged. Driver messages can include
        # the host, port and database name, and this runs on every poll.
        logger.warning("Health check failed: %s", type(exc).__name__)
        body = HealthUnavailableResponse(status="unavailable", detail=UNAVAILABLE_DETAIL)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=body.model_dump(), headers=_NO_STORE
        )
    response.headers.update(_NO_STORE)
    return HealthResponse(status="ok")
