import logging
import smtplib
import ssl
from collections.abc import Callable
from email.message import EmailMessage

from ..config import Settings

logger = logging.getLogger(__name__)

# (to, subject, body). Routes depend on this shape rather than on
# send_email directly, so tests can swap in a recorder (see
# api.deps.get_email_sender) and never open a socket.
EmailSender = Callable[[str, str, str], None]


def send_email(settings: Settings, to: str, subject: str, body: str) -> None:
    """Synchronous on purpose: callers schedule it as a background task,
    which Starlette runs in a worker thread, so blocking SMTP I/O never
    stalls the event loop or delays the HTTP response."""
    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)

    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
            if settings.smtp_starttls:
                # A default context checks the certificate and host name.
                # Without one, smtplib encrypts but trusts any server, so
                # the SMTP password and reset codes could be intercepted.
                smtp.starttls(context=ssl.create_default_context())
            if settings.smtp_username and settings.smtp_password:
                smtp.login(settings.smtp_username, settings.smtp_password)
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException):
        # Logged, not raised: the HTTP response has already been sent, and
        # the body (which holds a reset code) must never reach the logs.
        logger.exception("Failed to send email %r to %s", subject, to)
