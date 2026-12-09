from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, status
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
from .rate_limit import GLOBAL_KEY, RATE_LIMITED_RESPONSE, RateLimits, client_ip, enforce, get_rate_limits

router = APIRouter(prefix="/auth", tags=["auth"])

_RESET_REQUESTED = "If an active account uses that email, a reset code has been sent to it."


@router.post("/login", response_model=TokenResponse, responses=RATE_LIMITED_RESPONSE)
async def login(
    body: LoginRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    limits: RateLimits = Depends(get_rate_limits),
) -> TokenResponse:
    # The address first, so a client that is already refused cannot use up
    # the global count or the attempts of the usernames it tries. The
    # global count next, so a flood of made-up usernames is refused before
    # it adds keys. The username is counted exactly as submitted, because
    # login matches it exactly. Every attempt is counted on arrival, so
    # requests that overlap the slow password check are all counted.
    enforce(limits.login_ip, client_ip(request))
    enforce(limits.login_global, GLOBAL_KEY)
    enforce(limits.login_username, body.username)
    try:
        user = await authenticate(session, body.username, body.password)
    except AuthenticationError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        ) from None

    # Only someone who knows the password gets here. Clearing the count
    # means the owner's own logins leave no window behind, whose early 429
    # or short Retry-After would tell others the name was in use recently.
    limits.login_username.clear(body.username)
    return TokenResponse(access_token=issue_token(user, settings))


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT, responses=RATE_LIMITED_RESPONSE)
async def change_password(
    body: ChangePasswordRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    limits: RateLimits = Depends(get_rate_limits),
) -> Response:
    # Before the current password is checked, so a stolen token cannot be
    # used to guess the password at bcrypt speed for the rest of its
    # lifetime. Keyed on the account, which the token has already proved.
    enforce(limits.change_password_user, str(user.id))
    try:
        await change_own_password(session, user, body.current_password, body.new_password)
    except IncorrectPasswordError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect") from None
    except CredentialsRevokedError:
        raise unauthorized() from None

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/password-reset/request",
    response_model=MessageResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses=RATE_LIMITED_RESPONSE,
)
async def request_password_reset(
    body: PasswordResetRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    send_email: EmailSender = Depends(get_email_sender),
    limits: RateLimits = Depends(get_rate_limits),
) -> MessageResponse:
    # Counted before the account lookup, for every address alike, so the
    # 429 cannot tell a registered address from an unknown one. The email
    # is already trimmed and lowercased by the schema, as it is stored.
    enforce(limits.reset_request_ip, client_ip(request))
    enforce(limits.reset_request_email, body.email)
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


@router.post("/password-reset/confirm", status_code=status.HTTP_204_NO_CONTENT, responses=RATE_LIMITED_RESPONSE)
async def confirm_password_reset(
    body: PasswordResetConfirm,
    request: Request,
    session: AsyncSession = Depends(get_session),
    limits: RateLimits = Depends(get_rate_limits),
) -> Response:
    # Per address only. Keying on the code would not help, because a
    # guesser sends a different code every time.
    enforce(limits.reset_confirm_ip, client_ip(request))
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
