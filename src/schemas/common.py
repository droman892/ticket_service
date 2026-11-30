"""Input types shared by every schema and route.

Each one closes a gap between what Pydantic accepts and what PostgreSQL or
bcrypt can actually handle. Without them the request passes validation and
then fails deeper down as a 500, instead of a 422 that names the field.
"""

from typing import Annotated, Any

from fastapi import Path
from pydantic import AfterValidator, BaseModel, Field, StringConstraints, field_validator

from ..core.security import BCRYPT_MAX_BYTES

# Primary keys are PostgreSQL INTEGER (int4). asyncpg refuses to send a
# larger Python int at all, so an unchecked id becomes a driver error.
INT4_MAX = 2**31 - 1

DbId = Annotated[int, Field(ge=1, le=INT4_MAX)]
DbIdPath = Annotated[int, Path(ge=1, le=INT4_MAX)]


NUL_MESSAGE = "must not contain a NUL character"


def reject_nul(value: str) -> str:
    """PostgreSQL text can't store or even compare a NUL character, so a
    query that receives one fails outright. JSON and URLs can both carry it
    ("\\u0000", "%00"), so every string that reaches the database is checked."""
    if "\x00" in value:
        raise ValueError(NUL_MESSAGE)
    return value


def _reject_nul_anywhere(value: Any) -> Any:
    if isinstance(value, str):
        reject_nul(value)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            _reject_nul_anywhere(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            _reject_nul_anywhere(key)
            _reject_nul_anywhere(item)
    return value


class RequestModel(BaseModel):
    """Base class for every request body. Rejects NUL in every string field,
    including fields typed as plain `str`, so a new field cannot forget the
    check. Query and path values get the same check from
    src/api/deps.py:reject_nul_in_url, which runs on every route."""

    @field_validator("*", mode="after")
    @classmethod
    def _no_nul_characters(cls, value: Any) -> Any:
        return _reject_nul_anywhere(value)


# Both text types below are plain string constraints, with no wrapping
# validator, so a max_length added where they are used (on the field, or
# inside a `| None`) still reports "String should have at most N
# characters". A wrapping validator would turn it into Pydantic's generic
# "N items after validation" message. NUL is rejected for every string by
# RequestModel (bodies) and reject_nul_in_url (query and path), which is
# why these types do not check it themselves.

# Any free text bound for a text column.
DbText = str

# Text that must say something: surrounding spaces are removed before the
# length is checked, so "   " can't pass as a customer name and max_length
# counts the text that is stored.
RequiredText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _within_bcrypt_limit(value: str) -> str:
    if len(value.encode("utf-8")) > BCRYPT_MAX_BYTES:
        raise ValueError(f"must be at most {BCRYPT_MAX_BYTES} bytes when UTF-8 encoded")
    return value


# min_length counts characters, which is what a person means by "8 long".
# The upper limit counts bytes, because that is bcrypt's limit: 72 ASCII
# characters fit, but only 36 accented ones.
Password = Annotated[str, Field(min_length=8), AfterValidator(_within_bcrypt_limit)]
