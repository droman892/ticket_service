from pydantic import BaseModel, Field

from .user import Email, Password


class LoginRequest(BaseModel):
    username: str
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
    code: str = Field(min_length=1, max_length=200)
    new_password: Password


class MessageResponse(BaseModel):
    detail: str
