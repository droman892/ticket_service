from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from ..models import Role


def _normalize_email(value: str) -> str:
    """A shape check, not proof the address exists — only a delivered email
    proves that. Deliberately loose so real addresses never fail it."""
    value = value.strip().lower()
    local, sep, domain = value.partition("@")
    if not sep or not local or "@" in domain or "." not in domain.strip(".") or any(c.isspace() for c in value):
        raise ValueError("must be a valid email address")
    return value


# max_length=254 is the longest address SMTP can carry (RFC 5321).
Email = Annotated[str, Field(max_length=254), AfterValidator(_normalize_email)]

# max_length=72 matches bcrypt's own input limit — bcrypt silently
# truncates anything longer, so we reject it explicitly instead.
Password = Annotated[str, Field(min_length=8, max_length=72)]


class UserCreate(BaseModel):
    username: str = Field(min_length=1, max_length=50)
    email: Email
    password: Password
    role: Role


class UserUpdate(BaseModel):
    email: Email | None = None
    role: Role | None = None
    is_active: bool | None = None
    password: Password | None = None


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: str
    role: Role
    is_active: bool
    created_at: datetime
    updated_at: datetime
