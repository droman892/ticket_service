"""Unauthenticated liveness and database check for container healthchecks
and uptime monitors.

The check takes its database from the request's `get_session` dependency
rather than from the engine directly. It then uses the same connection pool
as every other route, so a pool that is exhausted or misconfigured shows up
here too, and the tests can point it at the test database the same way they
do for every other route.

The probe itself runs in a task with its own short-lived session, so the
response never waits on a database that has stopped answering. Cancelling
a query that is already running makes asyncpg send PostgreSQL a cancel
request on a new connection and wait, with no time limit, for the server
to close it. A server that accepted the connection and then went silent
never closes it, so awaiting the cancelled query would hold the request
until the operating system gives up on the socket. A probe that times out,
or whose request is cancelled, has its connection aborted instead, which ends that wait, so the probe
unwinds at once and holds no connection after the response.
"""

import asyncio
import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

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

# Probes that have not finished, including any that timed out or whose
# request was cancelled and are still unwinding. asyncio keeps only a weak
# reference to a task, so these strong ones stop a task from being
# collected halfway through. Each one leaves the set when it finishes.
_unwinding: set[asyncio.Task[None]] = set()


class _Probe:
    """One run of the health query, with a way to abort its connection.

    The probe has its own session, because its task can outlive the
    request and the request's session is closed when the request ends.
    Leaving the session block returns the connection to the pool, so a
    monitor polling every few seconds never keeps one checked out."""

    def __init__(self, bind: AsyncEngine | AsyncConnection) -> None:
        self.bind = bind
        self._driver_connection: Any = None

    async def run(self) -> None:
        async with AsyncSession(self.bind) as session:
            connection = await session.connection()
            raw = await connection.get_raw_connection()
            self._driver_connection = raw.driver_connection
            try:
                await session.execute(HEALTH_PROBE)
                # Closed here, not by the block's exit, because closing sends
                # a ROLLBACK that a silent database never answers, and the
                # block's exit shields its close from cancellation. Here the
                # connection can still be aborted.
                await session.close()
            finally:
                # The close hands the connection back to the pool, where
                # another request may use it, so abort must never reach it
                # after this point.
                self._driver_connection = None

    def abort(self) -> None:
        """Drops the connection's socket at once. asyncpg's terminate()
        does not wait for the server, and it also cancels the pending
        cancel request, so the probe unwinds straight away and the pool
        discards the connection. Before a connection exists there is
        nothing to drop, and cancelling the task alone stops a connect or
        a wait for the pool promptly."""
        if self._driver_connection is not None:
            self._driver_connection.terminate()


def _stop(probe: _Probe, task: asyncio.Task[None]) -> None:
    """Ends a probe whose result is no longer wanted. The connection is
    aborted first, so the cancelled query does not wait on the server. A
    probe that already finished has nothing to stop, and its connection is
    back in the pool."""
    if task.done():
        return
    probe.abort()
    task.cancel()


def _unavailable(reason: str) -> JSONResponse:
    # Only a short reason or the exception type is logged. Driver messages
    # can include the host, port and database name, and this runs on every
    # poll.
    logger.warning("Health check failed: %s", reason)
    body = HealthUnavailableResponse(status="unavailable", detail=UNAVAILABLE_DETAIL)
    return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content=body.model_dump(), headers=_NO_STORE)


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": HealthUnavailableResponse}},
)
async def health(response: Response, session: AsyncSession = Depends(get_session)) -> HealthResponse | JSONResponse:
    if session.bind is None:  # pragma: no cover (get_session always binds an engine)
        return _unavailable("no database configured")
    # The timeout also covers connecting and waiting for a pooled
    # connection, because the probe's session opens its connection lazily.
    probe = _Probe(session.bind)
    task = asyncio.create_task(probe.run())
    # Tracked from the start, not only after a timeout, because the request
    # itself can be cancelled while it waits, and then nothing else holds
    # the probe.
    _unwinding.add(task)
    task.add_done_callback(_unwinding.discard)
    # Reading the outcome when it lands keeps asyncio from logging
    # "exception was never retrieved" for a probe whose result nobody reads.
    task.add_done_callback(lambda finished: finished.cancelled() or finished.exception())
    try:
        done, _ = await asyncio.wait({task}, timeout=HEALTH_CHECK_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        # asyncio.wait leaves the task running when its caller is cancelled.
        # Left alone on a silent database it would hold its connection until
        # the operating system gave up on the socket.
        _stop(probe, task)
        raise
    if not done:
        _stop(probe, task)
        return _unavailable("TimeoutError")
    # Any failure of the probe means the database is unavailable. A narrower
    # list misses driver errors raised while connecting (a missing
    # database, a refused login, too many connections), which SQLAlchemy
    # does not wrap and which would otherwise surface as a 500 with a
    # traceback naming the user or database.
    error = task.exception()
    if error is not None:
        return _unavailable(type(error).__name__)
    response.headers.update(_NO_STORE)
    return HealthResponse(status="ok")
