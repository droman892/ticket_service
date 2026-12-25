"""send_email against a stand-in for smtplib.SMTP, so no socket is opened.

The function runs as a background task after the HTTP response has gone
out, so its contract is to deliver or to log, never to raise for an SMTP
or network failure, and never to write the body (a reset code) or the
SMTP password to the log.
"""

import logging
import smtplib
import ssl
from email.message import EmailMessage
from types import TracebackType
from typing import Any

import pytest

from src.config import Settings, get_settings
from src.core import email
from src.core.email import send_email

BODY = "Reset code: SECRET-CODE-123"
PASSWORD = "smtp-pa55word-value"  # noqa: S105 (a test value, checked for absence in the log)


class FakeSMTP:
    """Records every call made on it. `fail_on` names the step that raises,
    so each stage of a send can fail in turn."""

    instances: list["FakeSMTP"] = []

    def __init__(self, host: str, port: int, timeout: float, *, fail_on: str | None, error: Exception) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.sent: list[EmailMessage] = []
        self.closed = False
        self._fail_on, self._error = fail_on, error
        FakeSMTP.instances.append(self)
        self._step("connect")

    def _step(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))
        if self._fail_on == name:
            raise self._error

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.closed = True

    def starttls(self, context: ssl.SSLContext | None = None) -> None:
        self.tls_context = context
        self._step("starttls")

    def login(self, user: str, password: str) -> None:
        self._step("login", user, password)

    def send_message(self, message: EmailMessage) -> None:
        self._step("send_message")
        self.sent.append(message)


def _install(monkeypatch: pytest.MonkeyPatch, fail_on: str | None = None, error: Exception | None = None) -> None:
    FakeSMTP.instances = []

    def factory(host: str, port: int, timeout: float) -> FakeSMTP:
        return FakeSMTP(host, port, timeout, fail_on=fail_on, error=error or OSError("unreachable"))

    monkeypatch.setattr(email.smtplib, "SMTP", factory)


def _settings(**overrides: object) -> Settings:
    base = {"smtp_host": "mail.test", "smtp_port": 2525, "smtp_from": "service@test"}
    return get_settings().model_copy(update={**base, **overrides})


def test_a_plain_send_connects_with_a_timeout_and_sends_the_message_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch)

    send_email(_settings(smtp_starttls=False, smtp_username=None, smtp_password=None), "user@test", "Subject", BODY)

    (smtp,) = FakeSMTP.instances
    # A timeout keeps a dead mail server from holding a worker thread forever.
    assert (smtp.host, smtp.port, smtp.timeout) == ("mail.test", 2525, 10)
    assert [name for name, _ in smtp.calls] == ["connect", "send_message"]
    (message,) = smtp.sent
    assert (message["From"], message["To"], message["Subject"]) == ("service@test", "user@test", "Subject")
    assert message.get_content() == BODY + "\n"
    assert smtp.closed


def test_starttls_comes_before_login_and_login_before_the_send(monkeypatch: pytest.MonkeyPatch) -> None:
    # Logging in before STARTTLS would send the password in clear text.
    _install(monkeypatch)

    send_email(_settings(smtp_starttls=True, smtp_username="mailer", smtp_password=PASSWORD), "u@test", "S", BODY)

    (smtp,) = FakeSMTP.instances
    assert smtp.calls == [("connect", ()), ("starttls", ()), ("login", ("mailer", PASSWORD)), ("send_message", ())]


def test_starttls_verifies_the_server_certificate_and_host_name(monkeypatch: pytest.MonkeyPatch) -> None:
    # Without a context, smtplib's STARTTLS checks neither the certificate
    # nor the host name, so anyone in the network path could read the SMTP
    # password and every reset code.
    _install(monkeypatch)

    send_email(_settings(smtp_starttls=True, smtp_username="mailer", smtp_password=PASSWORD), "u@test", "S", BODY)

    context = FakeSMTP.instances[0].tls_context
    assert context is not None
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


@pytest.mark.parametrize(("username", "password"), [("mailer", None), (None, PASSWORD), ("mailer", "")])
def test_no_login_is_attempted_without_both_a_username_and_a_password(
    monkeypatch: pytest.MonkeyPatch, username: str | None, password: str | None
) -> None:
    _install(monkeypatch)

    send_email(_settings(smtp_username=username, smtp_password=password), "u@test", "S", BODY)

    assert "login" not in [name for name, _ in FakeSMTP.instances[0].calls]


@pytest.mark.parametrize(
    ("fail_on", "error"),
    [
        ("connect", ConnectionRefusedError("connection refused")),
        ("connect", TimeoutError("timed out")),
        ("starttls", smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server.")),
        ("login", smtplib.SMTPAuthenticationError(535, b"5.7.8 Authentication credentials invalid")),
        ("send_message", smtplib.SMTPRecipientsRefused({"u@test": (550, b"No such user")})),
        ("send_message", smtplib.SMTPServerDisconnected("Connection unexpectedly closed")),
    ],
)
def test_an_smtp_or_network_failure_is_logged_with_its_cause_and_not_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fail_on: str, error: Exception
) -> None:
    _install(monkeypatch, fail_on=fail_on, error=error)
    settings = _settings(smtp_starttls=True, smtp_username="mailer", smtp_password=PASSWORD)

    with caplog.at_level(logging.ERROR, logger=email.__name__):
        send_email(settings, "user@test", "Your reset code", BODY)

    (record,) = caplog.records
    assert record.levelno == logging.ERROR
    assert record.getMessage() == "Failed to send email 'Your reset code' to user@test"
    assert record.exc_info is not None and record.exc_info[1] is error
    # The traceback text is what reaches the log file, so check it too.
    logged = caplog.text
    assert "SECRET-CODE-123" not in logged
    assert PASSWORD not in logged


def test_an_error_that_is_not_an_smtp_or_network_failure_still_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    # Only delivery failures are absorbed. A programming error must surface
    # rather than vanish into a log line that looks like a mail outage.
    _install(monkeypatch, fail_on="send_message", error=TypeError("bug"))

    with pytest.raises(TypeError, match="bug"):
        send_email(_settings(), "u@test", "S", BODY)
