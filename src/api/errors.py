from collections.abc import Sequence
from typing import Any

from fastapi import Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ..schemas.errors import ConflictResponse, FieldConflict, FieldError, ValidationErrorResponse


class ConflictError(Exception):
    """Raised by routers instead of HTTPException(409), because
    HTTPException can only carry "detail" and a conflict also reports
    which field clashed in "errors"."""

    def __init__(self, detail: str, errors: list[FieldConflict]) -> None:
        self.body = ConflictResponse(detail=detail, errors=errors)


async def conflict_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, ConflictError)  # noqa: S101 (narrows the type for mypy because Starlette only routes ConflictError here)
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT, content=exc.body.model_dump(mode="json", exclude_none=True)
    )


def validation_error(location: str, field: str, message: str) -> RequestValidationError:
    """For 422s the app decides itself (after Pydantic has passed the
    input), so they come out of the same handler, in the same shape, as
    Pydantic's own."""
    return RequestValidationError([{"loc": (location, field), "msg": message, "type": "value_error"}])


def _to_field_error(error: dict[str, Any]) -> FieldError:
    location, *path = error["loc"]
    message = str(error["msg"]).removeprefix("Value error, ")
    # A loc of just ("body",) means the body itself was missing or not JSON.
    return FieldError(
        field=".".join(str(part) for part in path) or str(location), location=str(location), message=message
    )


async def validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)  # noqa: S101 (narrows the type for mypy because Starlette only routes RequestValidationError here)
    errors: Sequence[dict[str, Any]] = exc.errors()
    body = ValidationErrorResponse(detail="Request validation failed", errors=[_to_field_error(e) for e in errors])
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, content=body.model_dump(mode="json"))


# Passed to a route's `responses=` so /docs shows the 409 body shape.
CONFLICT_RESPONSE: dict[int | str, dict[str, object]] = {409: {"model": ConflictResponse}}

# Passed to include_router so every route's /docs entry shows this 422
# shape instead of FastAPI's built-in one.
VALIDATION_RESPONSE: dict[int | str, dict[str, object]] = {422: {"model": ValidationErrorResponse}}
