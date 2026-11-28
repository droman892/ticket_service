"""Input types shared by every schema and route.

Each one closes a gap between what Pydantic accepts and what PostgreSQL or
bcrypt can actually handle. Without them the request passes validation and
then fails deeper down as a 500, instead of a 422 that names the field.
"""

from typing import Annotated, Any

from fastapi import Path
from pydantic import AfterValidator, BeforeValidator, Field

from ..core.security import BCRYPT_MAX_BYTES

# Primary keys are PostgreSQL INTEGER (int4). asyncpg refuses to send a
# larger Python int at all, so an unchecked id becomes a driver error.
INT4_MAX = 2**31 - 1

DbId = Annotated[int, Field(ge=1, le=INT4_MAX)]
DbIdPath = Annotated[int, Path(ge=1, le=INT4_MAX)]


def reject_nul(value: str) -> str:
    """PostgreSQL text can't store or even compare a NUL character, so a
    query that receives one fails outright. JSON and URLs can both carry it
    ("\\u0000", "%00"), so every string that reaches the database is checked."""
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    return value


def _strip(value: Any) -> Any:
    # Before validation, so max_length counts the text that is stored.
    return value.strip() if isinstance(value, str) else value


def _require_content(value: str) -> str:
    if not value:
        raise ValueError("must not be blank")
    return value


# Any free text bound for a text column.
DbText = Annotated[str, AfterValidator(reject_nul)]

# Text that must say something: surrounding spaces are removed, and
# whitespace alone is rejected, so "   " can't pass as a customer name.
RequiredText = Annotated[str, BeforeValidator(_strip), AfterValidator(reject_nul), AfterValidator(_require_content)]


def _within_bcrypt_limit(value: str) -> str:
    if len(value.encode("utf-8")) > BCRYPT_MAX_BYTES:
        raise ValueError(f"must be at most {BCRYPT_MAX_BYTES} bytes when UTF-8 encoded")
    return value


# min_length counts characters, which is what a person means by "8 long".
# The upper limit counts bytes, because that is bcrypt's limit: 72 ASCII
# characters fit, but only 36 accented ones.
Password = Annotated[str, Field(min_length=8), AfterValidator(_within_bcrypt_limit)]
