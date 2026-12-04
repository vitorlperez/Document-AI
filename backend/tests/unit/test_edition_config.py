"""Edition flags (ADR-0024): cloud/workos/resend by default, self-host guards."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings

DB = "postgresql+psycopg://test:test@localhost/test"
PROXY = {"auth_proxy_secret": "test-only-proxy-secret-at-least-32-chars", "auth_trusted_proxy_cidrs": "10.0.0.0/8"}
EDITION_ENV = ("DEPLOYMENT_MODE", "AUTH_PROVIDER", "EMAIL_PROVIDER", "BILLING_PROVIDER", "ENVIRONMENT",
               "SMTP_HOST", "WORKOS_API_KEY", "WORKOS_CLIENT_ID")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in EDITION_ENV:
        monkeypatch.delenv(name, raising=False)


def make(**overrides) -> Settings:
    return Settings(_env_file=None, database_url=DB, **overrides)


def test_defaults_keep_cloud_behaviour():
    s = make()
    assert (s.deployment_mode, s.auth_provider, s.email_provider) == ("cloud", "workos", "resend")
    assert s.billing_provider == "none"


def test_self_host_rejects_stripe():
    with pytest.raises(ValidationError, match="DEPLOYMENT_MODE=self_host requires BILLING_PROVIDER=none"):
        make(deployment_mode="self_host", billing_provider="stripe", stripe_api_key="rk_test_x",
             stripe_webhook_secret="whsec_x")


def test_production_settings_without_workos_keys_builds():
    """Worker, Beat, MCP and scripts load Settings in production without WorkOS keys."""
    assert make(environment="production", **PROXY).auth_provider == "workos"


def test_self_host_accepts_empty_billing_provider():
    assert make(deployment_mode="self_host", billing_provider="", auth_provider="local", bootstrap_admin_email="a@example.com").deployment_mode == "self_host"


def test_self_host_local_without_billing_is_ok():
    s = make(deployment_mode="self_host", auth_provider="local", billing_provider="none",
             bootstrap_admin_email="a@example.com", environment="production", **PROXY)
    assert s.auth_provider == "local"


def test_smtp_requires_host():
    with pytest.raises(ValidationError, match="SMTP_HOST"):
        make(email_provider="smtp")
    assert make(email_provider="smtp", smtp_host="mail.example.com",
                invitation_from_email="no-reply@example.com").smtp_port == 587


def test_self_host_requires_local_auth_provider():
    with pytest.raises(ValidationError, match="self_host requires AUTH_PROVIDER=local"):
        make(deployment_mode="self_host", billing_provider="none", auth_provider="workos", bootstrap_admin_email="a@example.com")


@pytest.mark.parametrize("value", [None, "", "not-an-email"])
def test_self_host_requires_bootstrap_admin_email(value):
    with pytest.raises(ValidationError, match="BOOTSTRAP_ADMIN_EMAIL"):
        make(deployment_mode="self_host", billing_provider="none", auth_provider="local", bootstrap_admin_email=value)


def test_cloud_needs_neither_local_auth_nor_bootstrap_email():
    s = make(deployment_mode="cloud")
    assert s.auth_provider == "workos" and s.bootstrap_admin_email is None
