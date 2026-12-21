"""One e-mail, one SMTP attempt. Stages are tracked so a failure before DATA is never confused with an unknown outcome."""

import smtplib
from email import policy
from email.message import EmailMessage
from email.utils import formatdate

from .routing import ALLOWED_RECIPIENTS

SENDER = "router@example.com"


class SmtpUnavailable(Exception):
    pass


class SmtpRejected(Exception):
    pass


class DeliveryUnknown(Exception):
    pass


class RecipientNotAllowed(Exception):
    pass


def build_message(*, to: str, reply_to: str, body: str, request_id: str, message_id: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = SENDER
    msg["To"] = to
    msg["Reply-To"] = reply_to
    msg["Subject"] = f"Zgłoszenie {request_id[:8]}"
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = message_id
    msg["X-Request-ID"] = request_id
    msg.set_content(body, charset="utf-8", cte="quoted-printable")
    return msg


def envelope_recipient(msg: EmailMessage) -> str:
    """The only source of the SMTP recipient is the single To header, re-checked against the closed list."""
    to_headers = msg.get_all("To") or []
    if len(to_headers) != 1 or any(msg.get(h) for h in ("Cc", "Bcc")):
        raise RecipientNotAllowed("headers")
    recipient = str(to_headers[0])
    if recipient not in ALLOWED_RECIPIENTS:
        raise RecipientNotAllowed("not_in_list")
    return recipient


def send(msg: EmailMessage, host: str, port: int, timeout_s: float) -> str:
    """Exactly one envelope recipient, taken from To. Never retries. Returns the recipient."""
    recipient = envelope_recipient(msg)  # before any connection
    data = msg.as_bytes(policy=policy.SMTP)
    stage, smtp = "connect", None
    try:
        smtp = smtplib.SMTP(host, port, timeout=timeout_s)
        stage = "ehlo"
        if smtp.ehlo()[0] != 250:
            raise SmtpUnavailable(stage)
        stage = "mail_from"
        if smtp.mail(SENDER)[0] != 250:
            raise SmtpRejected(stage)
        stage = "rcpt_to"
        if smtp.rcpt(recipient)[0] not in (250, 251):
            raise SmtpRejected(stage)
        stage = "data"
        code = smtp.data(data)[0]
        # After the body is sent only a real 4xx/5xx is an explicit refusal; anything else
        # (e.g. smtplib's -1 for an unreadable reply) means we do not know whether it was accepted.
        if code == 250:
            return recipient
        if 400 <= code < 600:
            raise SmtpRejected(stage)
        raise DeliveryUnknown(stage)
    except (SmtpUnavailable, SmtpRejected, DeliveryUnknown):
        raise
    except smtplib.SMTPDataError as exc:  # DATA command refused before the body was sent
        raise SmtpRejected(stage) from exc
    except (OSError, smtplib.SMTPException) as exc:
        if stage == "data":
            raise DeliveryUnknown(stage) from exc
        raise SmtpUnavailable(stage) from exc
    finally:
        if smtp is not None:
            try:
                smtp.quit()
            except (OSError, smtplib.SMTPException):
                smtp.close()


def check_smtp(host: str, port: int, timeout_s: float) -> None:
    """Startup probe: connect and EHLO, no MAIL/DATA, so no message is ever created."""
    smtp = smtplib.SMTP(host, port, timeout=timeout_s)
    try:
        if smtp.ehlo()[0] != 250:
            raise SmtpUnavailable("ehlo")
    finally:
        try:
            smtp.quit()
        except (OSError, smtplib.SMTPException):
            smtp.close()
