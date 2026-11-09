from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from .api.auth import router as auth_router
from .api.errors import (
    VALIDATION_RESPONSE,
    ConflictError,
    conflict_error_handler,
    validation_error_handler,
)
from .api.tickets import router as tickets_router
from .api.users import router as users_router

app = FastAPI(title="Ticket Service")
app.add_exception_handler(ConflictError, conflict_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.include_router(auth_router, responses=VALIDATION_RESPONSE)
app.include_router(users_router, responses=VALIDATION_RESPONSE)
app.include_router(tickets_router, responses=VALIDATION_RESPONSE)
