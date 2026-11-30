from typing import Annotated

from pydantic import BaseModel, StringConstraints

from .common import NUL_FREE, DbText, Password, RequestModel
from .user import Email


class LoginRequest(RequestModel):
    # Deliberately no length or format rules on either field: login must
    # not reveal anything about what a valid username or password looks
    # like. The NUL check only stops a value the database can't compare.
    username: DbText
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"  # noqa: S105 (the OAuth2 token type name, not a secret)


class ChangePasswordRequest(RequestModel):
    current_password: str
    new_password: Password


class PasswordResetRequest(RequestModel):
    email: Email


class PasswordResetConfirm(RequestModel):
    code: Annotated[str, StringConstraints(min_length=1, max_length=200), NUL_FREE]
    new_password: Password


class MessageResponse(BaseModel):
    detail: str
