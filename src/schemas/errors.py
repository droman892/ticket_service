from pydantic import BaseModel


class FieldConflict(BaseModel):
    field: str
    value: str
    # The id of the existing resource that caused the conflict, so a client
    # can fetch it. Only set where the caller is allowed to see that
    # resource anyway (tickets), never for user accounts.
    existing_id: int | None = None


class ConflictResponse(BaseModel):
    """Body of every 409, following the spec's {"detail", "errors"} shape
    (requirements.md §4) so clients can handle all conflicts one way."""

    detail: str
    errors: list[FieldConflict]


class FieldError(BaseModel):
    field: str
    # Where the field was sent: "body", "query", "path" or "file".
    location: str
    message: str


class ValidationErrorResponse(BaseModel):
    """Body of every 422. Unlike FastAPI's default, it never echoes the
    submitted value, so a rejected password can't appear in a response or
    in any log that records response bodies."""

    detail: str
    errors: list[FieldError]
