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
from .api.health import router as health_router
from .api.tickets import IMPORT_SIZE_ERROR, MAX_IMPORT_FILE_SIZE
from .api.tickets import router as tickets_router
from .api.upload_limit import UploadSizeLimit
from .api.users import router as users_router

# Room for the multipart boundaries and part headers around the file, so a
# file of exactly the limit is not refused by its framing. The route still
# enforces the exact limit on the file itself.
_MULTIPART_OVERHEAD = 64 * 1024

app = FastAPI(title="Ticket Service", dependencies=[Depends(reject_nul_in_url)])
app.add_middleware(
    UploadSizeLimit,
    path="/tickets/import",
    max_body_bytes=MAX_IMPORT_FILE_SIZE + _MULTIPART_OVERHEAD,
    detail=IMPORT_SIZE_ERROR,
)
app.add_exception_handler(ConflictError, conflict_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.include_router(health_router, responses=VALIDATION_RESPONSE)
app.include_router(auth_router, responses=VALIDATION_RESPONSE)
app.include_router(users_router, responses=VALIDATION_RESPONSE)
app.include_router(tickets_router, responses=VALIDATION_RESPONSE)
