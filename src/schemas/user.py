from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from ..models import Role
from .common import NOT_BLANK, Password, RequestModel, reject_nul


def _normalize_email(value: str) -> str:
    """A shape check, not proof the address exists — only a delivered email
    proves that. Deliberately loose so real addresses never fail it."""
    value = reject_nul(value).strip().lower()
    local, sep, domain = value.partition("@")
    if not sep or not local or "@" in domain or "." not in domain.strip(".") or any(c.isspace() for c in value):
        raise ValueError("must be a valid email address")
    return value


# max_length=254 is the longest address SMTP can carry (RFC 5321).
Email = Annotated[str, Field(max_length=254), AfterValidator(_normalize_email)]


Username = Annotated[str, StringConstraints(max_length=50), NOT_BLANK]


class UserCreate(RequestModel):
    username: Username
    email: Email
    password: Password
    role: Role


class UserUpdate(RequestModel):
    email: Email | None = None
    role: Role | None = None
    is_active: bool | None = None
    password: Password | None = None


class AgentResponse(BaseModel):
    """What any logged-in user may see of an agent. No email address."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    is_active: bool


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: str
    role: Role
    is_active: bool
    created_at: datetime
    updated_at: datetime
