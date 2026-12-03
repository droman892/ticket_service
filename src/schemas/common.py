"""Input types shared by every schema and route.

Each one closes a gap between what Pydantic accepts and what PostgreSQL or
bcrypt can actually handle. Without them the request passes validation and
then fails deeper down as a 500, instead of a 422 that names the field.
"""

from typing import Annotated, Any

from fastapi import Path
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, field_validator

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
    elif isinstance(value, BaseModel):
        # A nested model is checked here whatever its base class, because a
        # rule that nested models must subclass RequestModel is one a new
        # schema can forget, and forgetting it would let NUL through
        # silently. Iterating a model yields its fields and any extras.
        for _, item in value:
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


def _nul_free(value: Any) -> Any:
    return reject_nul(value) if isinstance(value, str) else value


def _stripped_and_not_blank(value: Any) -> Any:
    # Python's str.strip(), not pydantic's strip_whitespace, because the
    # latter keeps the ASCII separator controls \x1c-\x1f and a value made
    # only of them would pass as content.
    if isinstance(value, str):
        value = reject_nul(value).strip()
        if not value:
            raise ValueError("must not be blank")
    return value


# Free text bound for a text column. The type rejects NUL itself, so it
# stays safe outside RequestModel, for example in a query parameter or a
# plain BaseModel.
NUL_FREE = BeforeValidator(_nul_free)

# Text that must say something. Surrounding whitespace is removed first, so
# "   " can't pass as a customer name. NUL is rejected too.
NOT_BLANK = BeforeValidator(_stripped_and_not_blank)

DbText = Annotated[str, NUL_FREE]
RequiredText = Annotated[str, NOT_BLANK]

# A text type with a length limit is written out in full, with the limit
# before the validator, for example
#   Customer = Annotated[str, StringConstraints(max_length=30), NOT_BLANK]
# Pydantic then applies the limit to the string itself and reports "String
# should have at most N characters", on a required and on an optional
# (`| None`) field alike. A limit added on the field, or wrapped around
# DbText or RequiredText, sits outside the validator, and Pydantic reports
# its generic "N items after validation" instead. The validator still runs
# first, so the limit counts the stripped text that is stored.


def _within_bcrypt_limit(value: str) -> str:
    if len(value.encode("utf-8")) > BCRYPT_MAX_BYTES:
        raise ValueError(f"must be at most {BCRYPT_MAX_BYTES} bytes when UTF-8 encoded")
    return value


# min_length counts characters, which is what a person means by "8 long".
# The upper limit counts bytes, because that is bcrypt's limit: 72 ASCII
# characters fit, but only 36 accented ones.
Password = Annotated[str, Field(min_length=8), AfterValidator(_within_bcrypt_limit)]
