import logging
import smtplib
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.organizations.delivery import (
    INVITATION_SUBJECT,
    EmailInvitationDelivery,
    InvitationDeliveryUnavailable,
    LogEmailDelivery,
    ResendEmailDelivery,
    ResendInvitationDelivery,
    SmtpEmailDelivery,
    build_email_delivery,
    build_invitation_delivery,
)

DB = "postgresql+psycopg://u:p@localhost:5432/db"


def make_settings(**values):
    return Settings(_env_file=None, database_url=DB, **values)


def smtp(**overrides):
    args = {"host": "smtp.local", "port": 587, "username": "user", "password": "s3cret-pw", "use_tls": True,
            "from_email": "no-reply@example.com", "timeout": 7}
    return SmtpEmailDelivery(**(args | overrides))


def fake_client():
    client = MagicMock()
    client.__enter__.return_value = client
    return client


def send(delivery):
    return delivery.send_email(recipient="a@b.com", subject="Código", html="<p>123456</p>", text="123456")


def test_smtp_starttls_login_and_message_fields():
    client = fake_client()
    with patch("app.organizations.delivery.smtplib.SMTP", return_value=client) as factory:
        assert send(smtp()) is True
    factory.assert_called_once_with("smtp.local", 587, timeout=7)
    client.starttls.assert_called_once()
    client.login.assert_called_once_with("user", "s3cret-pw")
    message = client.send_message.call_args.args[0]
    assert message["From"] == "no-reply@example.com"
    assert message["To"] == "a@b.com"
    assert message["Subject"] == "Código"
    assert "123456" in message.get_body(("plain",)).get_content()
    assert "<p>123456</p>" in message.get_body(("html",)).get_content()


def test_smtp_without_tls_or_username_skips_both():
    client = fake_client()
    with patch("app.organizations.delivery.smtplib.SMTP", return_value=client):
        assert send(smtp(use_tls=False, username=None, password=None)) is True
    client.starttls.assert_not_called()
    client.login.assert_not_called()


@pytest.mark.parametrize("error", [ConnectionRefusedError("down"), smtplib.SMTPAuthenticationError(535, b"bad"),
                                   TimeoutError("slow")])
def test_smtp_failure_returns_false_without_secrets_in_log(error, caplog):
    with patch("app.organizations.delivery.smtplib.SMTP", side_effect=error), caplog.at_level(logging.DEBUG):
        assert send(smtp()) is False
    assert "s3cret-pw" not in caplog.text
    assert "a@b.com" not in caplog.text


def test_smtp_unconfigured_returns_false():
    with patch("app.organizations.delivery.smtplib.SMTP") as factory:
        assert send(smtp(host=None)) is False
    factory.assert_not_called()


def test_log_delivery_logs_code_not_smtp_password(caplog):
    settings = make_settings(email_provider="log", deployment_mode="self_host", billing_provider="none", auth_provider="local", bootstrap_admin_email="a@example.com",
                        secret_key="k" * 32, smtp_password=SecretStr("s3cret-pw"))
    with caplog.at_level(logging.DEBUG):
        assert send(build_email_delivery(settings)) is True
    assert "123456" in caplog.text and "a@b.com" in caplog.text and "Código" in caplog.text
    assert "s3cret-pw" not in caplog.text


def test_factory_picks_adapter_by_provider():
    assert isinstance(build_email_delivery(make_settings()), ResendEmailDelivery)
    assert isinstance(build_email_delivery(make_settings(email_provider="log", environment="development")), LogEmailDelivery)
    adapter = build_email_delivery(make_settings(email_provider="smtp", smtp_host="h", smtp_port=25,
                                            smtp_username="u", smtp_password=SecretStr("p"),
                                            smtp_use_tls=True, invitation_from_email="f@x.com"))
    assert isinstance(adapter, SmtpEmailDelivery)
    assert (adapter.host, adapter.port, adapter.username, adapter.password, adapter.use_tls, adapter.from_email) == (
        "h", 25, "u", "p", True, "f@x.com")


def test_log_provider_refused_in_cloud_production():
    with pytest.raises(ValidationError, match="EMAIL_PROVIDER=log"):
        make_settings(email_provider="log", deployment_mode="cloud", environment="production",
                      auth_proxy_secret="x" * 32, auth_trusted_proxy_cidrs="10.0.0.0/8")


def test_log_provider_refused_in_self_host_production():
    with pytest.raises(ValidationError, match="EMAIL_PROVIDER=log"):
        make_settings(email_provider="log", deployment_mode="self_host", billing_provider="none", auth_provider="local",
                      bootstrap_admin_email="a@example.com", secret_key="k" * 32, environment="production",
                      auth_proxy_secret="x" * 32, auth_trusted_proxy_cidrs="10.0.0.0/8")


def test_log_provider_allowed_outside_production():
    make_settings(email_provider="log", deployment_mode="cloud", environment="development")


def _invite(delivery):
    delivery.send(recipient="a@b.com", invitation_url="https://app/invite?token=tok123")


def test_invitation_factory_resend_default_is_unchanged():
    adapter = build_invitation_delivery(make_settings(resend_api_key=SecretStr("k"), invitation_from_email="f@x.com"))
    assert isinstance(adapter, ResendInvitationDelivery)
    assert (adapter.api_key, adapter.from_email) == ("k", "f@x.com")


def test_invitation_via_smtp_goes_through_smtp_adapter():
    client = fake_client()
    settings = make_settings(email_provider="smtp", smtp_host="h", invitation_from_email="f@x.com")
    adapter = build_invitation_delivery(settings)
    assert isinstance(adapter, EmailInvitationDelivery)
    with patch("app.organizations.delivery.smtplib.SMTP", return_value=client):
        _invite(adapter)
    message = client.send_message.call_args.args[0]
    assert message["To"] == "a@b.com"
    assert message["Subject"] == INVITATION_SUBJECT
    assert "token=tok123" in message.get_body(("html",)).get_content()


def test_invitation_via_log_is_logged(caplog):
    adapter = build_invitation_delivery(make_settings(email_provider="log"))
    assert isinstance(adapter, EmailInvitationDelivery)
    with caplog.at_level(logging.DEBUG):
        _invite(adapter)
    assert "token=tok123" in caplog.text and "a@b.com" in caplog.text


def test_invitation_failure_raises_unavailable(caplog):
    settings = make_settings(email_provider="smtp", smtp_host="h", invitation_from_email="f@x.com")
    with patch("app.organizations.delivery.smtplib.SMTP", side_effect=ConnectionRefusedError("down")), \
            pytest.raises(InvitationDeliveryUnavailable):
        _invite(build_invitation_delivery(settings))


def test_invitation_unconfigured_smtp_raises_unavailable():
    with pytest.raises(InvitationDeliveryUnavailable):
        _invite(EmailInvitationDelivery(smtp(host=None)))


def test_invitation_port_exception_raises_unavailable():
    failing = MagicMock()
    failing.send_email.side_effect = RuntimeError("boom")
    with pytest.raises(InvitationDeliveryUnavailable):
        _invite(EmailInvitationDelivery(failing))


def test_smtp_provider_requires_sender():
    with pytest.raises(ValidationError, match="INVITATION_FROM_EMAIL"):
        make_settings(email_provider="smtp", smtp_host="h")


def test_smtp_login_without_tls_is_refused():
    with pytest.raises(ValidationError, match="clear text"):
        make_settings(email_provider="smtp", smtp_host="h", invitation_from_email="f@x.com",
                      smtp_username="u", smtp_use_tls=False)


def test_smtp_port_465_uses_implicit_tls():
    client = fake_client()
    with patch("app.organizations.delivery.smtplib.SMTP_SSL", return_value=client) as factory, \
            patch("app.organizations.delivery.smtplib.SMTP") as plain:
        assert send(smtp(port=465)) is True
    assert factory.call_args.args == ("smtp.local", 465)
    plain.assert_not_called()
    client.starttls.assert_not_called()
    client.login.assert_called_once()


def test_skip_for_missing_configuration_is_a_warning(caplog):
    with caplog.at_level(logging.INFO):
        assert send(smtp(host=None)) is False
        assert ResendEmailDelivery(api_key=None, from_email=None).send_email(
            recipient="a@b.com", subject="s", html="h") is False
    assert [r.levelno for r in caplog.records] == [logging.WARNING, logging.WARNING]


def test_local_auth_without_resend_configuration_warns_at_load():
    # "document_intelligence" stops propagating once the app is configured: attach a handler directly.
    messages = []

    class Collect(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    handler = Collect(level=logging.WARNING)
    logger = logging.getLogger("document_intelligence.config")
    logger.addHandler(handler)
    try:
        make_settings(auth_provider="local")
    finally:
        logger.removeHandler(handler)
    assert any("will not be sent" in message for message in messages)


# --- B1: EMAIL_PROVIDER=log in production (ADR-0024) ---

PROD = {"environment": "production", "auth_proxy_secret": "x" * 32, "auth_trusted_proxy_cidrs": "10.0.0.0/8"}
SELF_HOST = {"deployment_mode": "self_host", "billing_provider": "none", "auth_provider": "local",
             "bootstrap_admin_email": "admin@example.com", "secret_key": "k" * 32}
SECRET_LINK = "https://app.example.com/reset?token=SEKRET-TOKEN-987654"


def test_log_provider_forced_in_production_never_logs_body_token_or_full_recipient(caplog):
    # Settings refuses log in production; if someone bypasses it (model_construct), the adapter still redacts.
    forced = make_settings(email_provider="smtp", smtp_host="h", invitation_from_email="f@x.com", **SELF_HOST, **PROD)
    forced = forced.model_copy(update={"email_provider": "log"})
    delivery = build_email_delivery(forced)
    assert isinstance(delivery, LogEmailDelivery) and delivery.redact is True
    with caplog.at_level(logging.DEBUG):
        assert delivery.send_email(recipient="maria.silva@example.com", subject="Redefinir senha",
                                   html=f'<a href="{SECRET_LINK}">ir</a>', text=f"Código 123456 {SECRET_LINK}") is True
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "SEKRET-TOKEN-987654" not in logged
    assert "123456" not in logged
    assert "maria.silva@example.com" not in logged
    assert "Redefinir senha" in logged
    assert "@example.com" in logged


def test_log_provider_outside_production_keeps_body_and_stays_quiet_at_boot(caplog):
    with caplog.at_level(logging.DEBUG):
        delivery = build_email_delivery(make_settings(email_provider="log", environment="development"))
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        delivery.send_email(recipient="a@b.com", subject="s", html="<p>x</p>", text="Código 123456")
    assert "Código 123456" in "\n".join(r.getMessage() for r in caplog.records)


def test_resend_default_in_cloud_production_does_not_warn(caplog):
    with caplog.at_level(logging.DEBUG):
        build_email_delivery(make_settings(environment="production", auth_proxy_secret="x" * 32,
                                           auth_trusted_proxy_cidrs="10.0.0.0/8"))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]



# --- B2: SMTP without TLS to a non-private host ---

def smtp_settings(**values):
    return make_settings(email_provider="smtp", invitation_from_email="f@x.com", **values)


@pytest.mark.parametrize("host", ["smtp.example.com", "8.8.8.8", "mail.internal.corp"])
def test_smtp_without_tls_to_public_host_warns(caplog, host):
    with caplog.at_level(logging.WARNING):
        build_email_delivery(smtp_settings(smtp_host=host, smtp_use_tls=False))
    assert any("SMTP_USE_TLS" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "::1", "10.1.2.3", "192.168.0.5", "172.16.4.4"])
def test_smtp_without_tls_to_loopback_or_private_host_is_quiet(caplog, host):
    with caplog.at_level(logging.WARNING):
        build_email_delivery(smtp_settings(smtp_host=host, smtp_use_tls=False))
    assert not [r for r in caplog.records if "SMTP_USE_TLS" in r.getMessage()]


def test_smtp_with_tls_to_public_host_is_quiet(caplog):
    with caplog.at_level(logging.WARNING):
        build_email_delivery(smtp_settings(smtp_host="smtp.example.com", smtp_use_tls=True))
    assert not [r for r in caplog.records if "SMTP_USE_TLS" in r.getMessage()]


def test_smtp_port_465_without_flag_is_implicit_tls_and_quiet(caplog):
    with caplog.at_level(logging.WARNING):
        build_email_delivery(smtp_settings(smtp_host="smtp.example.com", smtp_use_tls=False, smtp_port=465))
    assert not [r for r in caplog.records if "SMTP_USE_TLS" in r.getMessage()]
