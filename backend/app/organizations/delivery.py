"""Outbound invitation delivery boundary."""

import ipaddress
import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol

import requests
import resend
from resend.exceptions import ResendError

logger = logging.getLogger(__name__)


class InvitationDeliveryUnavailable(RuntimeError):
    """The invitation e-mail could not be handed to the provider."""


INVITATION_SUBJECT = "Você foi convidado para o Document Intelligence"


class InvitationDeliveryPort(Protocol):
    def send(self, *, recipient: str, invitation_url: str) -> None: ...


class ResendInvitationDelivery:
    def __init__(self, *, api_key: str | None, from_email: str | None):
        self.api_key = api_key
        self.from_email = from_email

    def send(self, *, recipient: str, invitation_url: str) -> None:
        if not self.api_key or not self.from_email:
            raise RuntimeError("invitation delivery is not configured")
        resend.api_key = self.api_key
        try:
            resend.Emails.send(
                {
                    "from": self.from_email,
                    "to": [recipient],
                    "subject": INVITATION_SUBJECT,
                    "html": f'<p>Você recebeu um convite.</p><p><a href="{invitation_url}">Aceitar convite</a></p>',
                }
            )
        except requests.RequestException as error:
            logger.error("invitation delivery transport failure: %s", type(error).__name__)
            raise InvitationDeliveryUnavailable("invitation delivery transport failure") from error
        except ResendError as error:
            # Provider rejections (unverified sender domain, sandbox sender, bad key, quota)
            # are operational failures, not server bugs: surface them as 503 without the token.
            logger.error("invitation delivery rejected by provider: code=%s type=%s", error.code, error.error_type)
            raise InvitationDeliveryUnavailable("invitation delivery rejected by provider") from error


class EmailDeliveryPort(Protocol):
    def send_email(self, *, recipient: str, subject: str, html: str, text: str | None = None) -> bool: ...


class ResendEmailDelivery:
    """Generic transactional e-mail on the same Resend boundary as invitations.

    Without a key or sender (local development) it logs and returns False; a provider
    failure is logged and returned as False so notifications never break a sync or job.
    """

    def __init__(self, *, api_key: str | None, from_email: str | None):
        self.api_key = api_key
        self.from_email = from_email

    def send_email(self, *, recipient: str, subject: str, html: str, text: str | None = None) -> bool:
        if not self.api_key or not self.from_email:
            logger.warning("e-mail delivery not configured; skipping notification e-mail")
            return False
        resend.api_key = self.api_key
        try:
            payload = {"from": self.from_email, "to": [recipient], "subject": subject, "html": html}
            if text is not None:
                payload["text"] = text
            resend.Emails.send(payload)
        except requests.RequestException as error:
            logger.error("notification e-mail transport failure: %s", type(error).__name__)
            return False
        except ResendError as error:
            logger.error("notification e-mail rejected by provider: code=%s type=%s", error.code, error.error_type)
            return False
        return True


SMTP_TIMEOUT_SECONDS = 15
SMTPS_PORT = 465


class SmtpEmailDelivery:
    """Generic transactional e-mail over SMTP (stdlib smtplib), for self-hosted instances.

    Same contract as the Resend adapter: unconfigured or failing delivery is logged (never with
    the password, recipient or body) and returned as False.
    """

    def __init__(self, *, host: str | None, port: int, username: str | None, password: str | None,
                 use_tls: bool, from_email: str | None, timeout: float = SMTP_TIMEOUT_SECONDS):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.use_tls = use_tls
        self.from_email = from_email
        self.timeout = timeout

    def send_email(self, *, recipient: str, subject: str, html: str, text: str | None = None) -> bool:
        if not self.host or not self.from_email:
            logger.warning("smtp e-mail delivery not configured; skipping e-mail")
            return False
        message = EmailMessage()
        message["From"] = self.from_email
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(text if text is not None else "Esta mensagem requer um cliente de e-mail com suporte a HTML.")
        message.add_alternative(html, subtype="html")
        try:
            if self.port == SMTPS_PORT:  # implicit TLS: the server speaks TLS from the first byte
                connection = smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout,
                                              context=ssl.create_default_context())
            else:
                connection = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
            with connection as client:
                if self.use_tls and self.port != SMTPS_PORT:
                    client.starttls(context=ssl.create_default_context())
                if self.username:
                    client.login(self.username, self.password or "")
                client.send_message(message)
        except (smtplib.SMTPException, OSError) as error:
            logger.error("smtp e-mail delivery failure: %s", type(error).__name__)
            return False
        return True


def _mask_recipient(recipient: str) -> str:
    local, _, domain = recipient.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


class LogEmailDelivery:
    """Writes the e-mail to the application log instead of sending it.

    The log is the operator's channel on a one-person self-hosted instance (verification and
    reset codes). In production (redact=True) it logs only the masked recipient and the subject:
    never the body, a token, a link or a code. Settings refuses this provider in a cloud
    production deployment; build_email_delivery warns loudly in any other production one.
    """

    def __init__(self, *, redact: bool = False):
        self.redact = redact

    def send_email(self, *, recipient: str, subject: str, html: str, text: str | None = None) -> bool:
        if self.redact:
            logger.warning("e-mail (log delivery, body redacted) to=%s subject=%s", _mask_recipient(recipient), subject)
        else:
            logger.warning("e-mail (log delivery) to=%s subject=%s body=%s", recipient, subject, text if text is not None else html)
        return True


def _is_production(settings) -> bool:
    return str(getattr(settings, "environment", "")).strip().lower() == "production"


def _is_local_host(host: str | None) -> bool:
    name = (host or "").strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        return False
    return address.is_loopback or address.is_private


def warn_insecure_email_config(settings) -> None:
    """Boot-time warnings for e-mail settings that are legal but unsafe. Never raises."""
    try:
        if settings.email_provider == "log" and _is_production(settings):
            logger.error(
                "EMAIL_PROVIDER=log in production: no e-mail is delivered (users never receive "
                "verification/reset/invitation messages). Use EMAIL_PROVIDER=smtp or resend.")
        if (settings.email_provider == "smtp" and not settings.smtp_use_tls and settings.smtp_port != SMTPS_PORT
                and not _is_local_host(settings.smtp_host)):
            logger.warning(
                "SMTP_USE_TLS=false with a non-local SMTP_HOST: e-mail (verification/reset codes, "
                "credentials) travels in clear text. Enable SMTP_USE_TLS or use a loopback/private host.")
    except Exception:  # a warning must never take a Worker/Beat/MCP process down
        logger.debug("e-mail configuration check failed", exc_info=True)


def build_email_delivery(settings) -> EmailDeliveryPort:
    warn_insecure_email_config(settings)
    provider = settings.email_provider
    if provider == "smtp":
        return SmtpEmailDelivery(
            host=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_username,
            password=settings.smtp_password.get_secret_value() if settings.smtp_password else None,
            use_tls=settings.smtp_use_tls,
            from_email=settings.invitation_from_email,
        )
    if provider == "log":
        return LogEmailDelivery(redact=_is_production(settings))
    key = settings.resend_api_key.get_secret_value() if settings.resend_api_key else None
    return ResendEmailDelivery(api_key=key, from_email=settings.invitation_from_email)


class EmailInvitationDelivery:
    """Invitation e-mail over any EmailDeliveryPort (SMTP, log).

    Same contract as ResendInvitationDelivery: a failed hand-off raises InvitationDeliveryUnavailable.
    """

    def __init__(self, email: EmailDeliveryPort):
        self.email = email

    def send(self, *, recipient: str, invitation_url: str) -> None:
        try:
            sent = self.email.send_email(
                recipient=recipient,
                subject=INVITATION_SUBJECT,
                html=f'<p>Você recebeu um convite.</p><p><a href="{invitation_url}">Aceitar convite</a></p>',
                text=f"Você recebeu um convite para o Document Intelligence: {invitation_url}",
            )
        except Exception as error:
            logger.error("invitation delivery failure: %s", type(error).__name__)
            raise InvitationDeliveryUnavailable("invitation delivery transport failure") from error
        if not sent:
            raise InvitationDeliveryUnavailable("invitation delivery is not available")


def build_invitation_delivery(settings) -> InvitationDeliveryPort:
    if settings.email_provider == "resend":
        key = settings.resend_api_key.get_secret_value() if settings.resend_api_key else None
        return ResendInvitationDelivery(api_key=key, from_email=settings.invitation_from_email)
    return EmailInvitationDelivery(build_email_delivery(settings))


def email_delivery_from_settings(settings) -> EmailDeliveryPort:
    return build_email_delivery(settings)
