from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError

from .api.agents import router as agents_router
from .api.auth import router as auth_router
from .api.body_limit import BodySizeLimit
from .api.cors import allow_origins
from .api.deps import reject_nul_in_url
from .api.errors import (
    VALIDATION_RESPONSE,
    ConflictError,
    conflict_error_handler,
    server_error_handler,
    validation_error_handler,
)
from .api.health import router as health_router
from .api.rate_limit import RateLimits
from .api.request_log import RequestLog
from .api.tickets import router as tickets_router
from .api.users import router as users_router
from .config import get_settings
from .core.logging import configure_logging


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # At startup rather than on import, so the test suite (which never runs
    # the lifespan) keeps pytest's own log capture.
    configure_logging(get_settings().log_level)
    yield


app = FastAPI(title="Ticket Service", dependencies=[Depends(reject_nul_in_url)], lifespan=lifespan)
# Built here rather than in the lifespan, which the test suite never runs.
# The suite replaces them with fresh ones before each test.
app.state.rate_limits = RateLimits.from_settings(get_settings())
# Every route gets the default body limit. A route that needs more, such as
# the CSV import, declares it with @body_limit (src/api/body_limit.py).
app.add_middleware(BodySizeLimit)
# Outside the body limit, so a browser can read its 413 too. Inside the
# request log, so preflight requests are logged like any other.
allow_origins(app, get_settings().cors_origins)
# Added last, so it is the outermost middleware the app adds, and its status
# and timing cover everything inside it, the body limit included.
app.add_middleware(RequestLog)
app.add_exception_handler(ConflictError, conflict_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
# Registered for Exception itself, which makes Starlette use it for every
# unhandled error in place of its plain-text 500.
app.add_exception_handler(Exception, server_error_handler)
app.include_router(health_router, responses=VALIDATION_RESPONSE)
app.include_router(auth_router, responses=VALIDATION_RESPONSE)
app.include_router(users_router, responses=VALIDATION_RESPONSE)
app.include_router(agents_router, responses=VALIDATION_RESPONSE)
app.include_router(tickets_router, responses=VALIDATION_RESPONSE)
