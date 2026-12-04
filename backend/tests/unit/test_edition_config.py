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


def test_workos_in_production_requires_keys():
    with pytest.raises(ValidationError, match="WORKOS_API_KEY and WORKOS_CLIENT_ID"):
        make(environment="production", **PROXY)


def test_workos_in_production_ok_with_keys():
    s = make(environment="production", workos_api_key="sk_test_unit", workos_client_id="client_unit", **PROXY)
    assert s.auth_provider == "workos"


def test_self_host_local_without_billing_is_ok():
    s = make(deployment_mode="self_host", auth_provider="local", billing_provider="none",
             environment="production", **PROXY)
    assert s.auth_provider == "local"


def test_smtp_requires_host():
    with pytest.raises(ValidationError, match="SMTP_HOST"):
        make(email_provider="smtp")
    assert make(email_provider="smtp", smtp_host="mail.example.com").smtp_port == 587
