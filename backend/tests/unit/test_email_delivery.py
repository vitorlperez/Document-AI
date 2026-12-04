import logging
import smtplib
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.organizations.delivery import (
    LogEmailDelivery,
    ResendEmailDelivery,
    SmtpEmailDelivery,
    build_email_delivery,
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
    settings = make_settings(email_provider="log", deployment_mode="self_host", billing_provider="none",
                        smtp_password=SecretStr("s3cret-pw"))
    with caplog.at_level(logging.DEBUG):
        assert send(build_email_delivery(settings)) is True
    assert "123456" in caplog.text and "a@b.com" in caplog.text and "Código" in caplog.text
    assert "s3cret-pw" not in caplog.text


def test_factory_picks_adapter_by_provider():
    assert isinstance(build_email_delivery(make_settings()), ResendEmailDelivery)
    assert isinstance(build_email_delivery(make_settings(email_provider="log", environment="development")), LogEmailDelivery)
    adapter = build_email_delivery(make_settings(email_provider="smtp", smtp_host="h", smtp_port=25,
                                            smtp_username="u", smtp_password=SecretStr("p"),
                                            smtp_use_tls=False, invitation_from_email="f@x.com"))
    assert isinstance(adapter, SmtpEmailDelivery)
    assert (adapter.host, adapter.port, adapter.username, adapter.password, adapter.use_tls, adapter.from_email) == (
        "h", 25, "u", "p", False, "f@x.com")


def test_log_provider_refused_in_cloud_production():
    with pytest.raises(ValidationError, match="EMAIL_PROVIDER=log"):
        make_settings(email_provider="log", deployment_mode="cloud", environment="production",
                      auth_proxy_secret="x" * 32, auth_trusted_proxy_cidrs="10.0.0.0/8")


def test_log_provider_allowed_in_cloud_development_and_self_host_production():
    make_settings(email_provider="log", deployment_mode="cloud", environment="development")
    make_settings(email_provider="log", deployment_mode="self_host", billing_provider="none", environment="production", auth_proxy_secret="x" * 32, auth_trusted_proxy_cidrs="10.0.0.0/8")
