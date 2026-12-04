from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError

from .api.auth import router as auth_router
from .api.errors import (
    VALIDATION_RESPONSE,
    ConflictError,
    conflict_error_handler,
    validation_error_handler,
)
from .api.deps import reject_nul_in_url
from .api.body_limit import BodySizeLimit
from .api.health import router as health_router
from .api.tickets import router as tickets_router
from .api.users import router as users_router

app = FastAPI(title="Ticket Service", dependencies=[Depends(reject_nul_in_url)])
# Every route gets the default body limit. A route that needs more, such as
# the CSV import, declares it with @body_limit (src/api/body_limit.py).
app.add_middleware(BodySizeLimit)
app.add_exception_handler(ConflictError, conflict_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.include_router(health_router, responses=VALIDATION_RESPONSE)
app.include_router(auth_router, responses=VALIDATION_RESPONSE)
app.include_router(users_router, responses=VALIDATION_RESPONSE)
app.include_router(tickets_router, responses=VALIDATION_RESPONSE)
