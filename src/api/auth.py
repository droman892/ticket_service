from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Settings, get_settings
from ..core.email import EmailSender
from ..db import get_session
from ..models import User
from ..schemas.auth import (
    ChangePasswordRequest,
    LoginRequest,
    MessageResponse,
    PasswordResetConfirm,
    PasswordResetRequest,
    TokenResponse,
)
from ..services.auth_service import AuthenticationError, authenticate, issue_token
from ..services.password_reset_service import InvalidResetCodeError, issue_reset_code, redeem_reset_code
from ..services.user_service import CredentialsRevokedError, IncorrectPasswordError, change_own_password
from .deps import get_current_user, get_email_sender, unauthorized

router = APIRouter(prefix="/auth", tags=["auth"])

_RESET_REQUESTED = "If an active account uses that email, a reset code has been sent to it."


@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginRequest,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> TokenResponse:
    try:
        user = await authenticate(session, body.username, body.password)
    except AuthenticationError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        ) from None

    return TokenResponse(access_token=issue_token(user, settings))


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: ChangePasswordRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        await change_own_password(session, user, body.current_password, body.new_password)
    except IncorrectPasswordError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect") from None
    except CredentialsRevokedError:
        raise unauthorized() from None

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/password-reset/request", response_model=MessageResponse, status_code=status.HTTP_202_ACCEPTED)
async def request_password_reset(
    body: PasswordResetRequest,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    send_email: EmailSender = Depends(get_email_sender),
) -> MessageResponse:
    issued = await issue_reset_code(session, body.email, settings)
    if issued is not None:
        # Sent after the response goes out, so SMTP latency or failure
        # can't make "account exists" responses slower or different.
        background_tasks.add_task(
            send_email,
            issued.email,
            "Your Ticket Service password reset code",
            _reset_email_body(issued.code, settings.password_reset_ttl_minutes),
        )

    return MessageResponse(detail=_RESET_REQUESTED)


@router.post("/password-reset/confirm", status_code=status.HTTP_204_NO_CONTENT)
async def confirm_password_reset(
    body: PasswordResetConfirm,
    session: AsyncSession = Depends(get_session),
) -> Response:
    try:
        await redeem_reset_code(session, body.code, body.new_password)
    except InvalidResetCodeError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid or expired reset code") from None

    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _reset_email_body(code: str, ttl_minutes: int) -> str:
    return (
        "A password reset was requested for your Ticket Service account.\n\n"
        f"Reset code: {code}\n\n"
        f"Send this code with your new password to POST /auth/password-reset/confirm within {ttl_minutes} minutes. "
        "The code works once.\n\n"
        "If you did not request this, ignore this email. Your password has not changed."
    )
