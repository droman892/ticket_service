from pydantic import BaseModel, Field

from .common import DbText, Password
from .user import Email


class LoginRequest(BaseModel):
    # Deliberately no length or format rules on either field: login must
    # not reveal anything about what a valid username or password looks
    # like. The NUL check only stops a value the database can't compare.
    username: DbText
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: Password


class PasswordResetRequest(BaseModel):
    email: Email


class PasswordResetConfirm(BaseModel):
    code: DbText = Field(min_length=1, max_length=200)
    new_password: Password


class MessageResponse(BaseModel):
    detail: str
