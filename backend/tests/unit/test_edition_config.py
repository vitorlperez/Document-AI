"""Edition flags (ADR-0024): cloud/workos/resend by default, self-host guards."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.identity.gateway import build_auth_gateway
from tests.cloud_sdk_marks import requires_workos

DB = "postgresql+psycopg://test:test@localhost/test"
PROXY = {"auth_proxy_secret": "test-only-proxy-secret-at-least-32-chars", "auth_trusted_proxy_cidrs": "10.0.0.0/8"}
EDITION_ENV = ("DEPLOYMENT_MODE", "AUTH_PROVIDER", "EMAIL_PROVIDER", "BILLING_PROVIDER", "ENVIRONMENT",
               "SMTP_HOST", "WORKOS_API_KEY", "WORKOS_CLIENT_ID", "SECRET_KEY")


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
    assert make(deployment_mode="self_host", billing_provider="", auth_provider="local", bootstrap_admin_email="a@example.com", secret_key=GOOD_KEY).deployment_mode == "self_host"


def test_self_host_local_without_billing_is_ok():
    s = make(deployment_mode="self_host", auth_provider="local", billing_provider="none",
             bootstrap_admin_email="a@example.com", environment="production", secret_key=GOOD_KEY, **PROXY)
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
        make(deployment_mode="self_host", billing_provider="none", auth_provider="local", bootstrap_admin_email=value, secret_key=GOOD_KEY)


def test_cloud_needs_neither_local_auth_nor_bootstrap_email():
    s = make(deployment_mode="cloud")
    assert s.auth_provider == "workos" and s.bootstrap_admin_email is None


# -- SECRET_KEY (peppers the local e-mail tokens): required only where the API builds the local gateway ----------
LOCAL = {"deployment_mode": "self_host", "billing_provider": "none", "auth_provider": "local", "bootstrap_admin_email": "a@example.com"}
GOOD_KEY = "test-secret-key-0123456789abcdef0123456789"


def test_settings_load_without_a_secret_key_even_in_self_host_local():
    """Worker, Beat and MCP load Settings in the self-host stack and never need the pepper."""
    assert make(**LOCAL).secret_key is None


@pytest.mark.parametrize("settings_kwargs", [LOCAL, {"auth_provider": "local"}], ids=["self_host", "cloud-local"])
@pytest.mark.parametrize("value", [None, "", "   ", "short", "x" * 31])
def test_api_gateway_local_requires_a_32_byte_secret_key(settings_kwargs, value):
    extra = {} if value is None else {"secret_key": value}
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        build_auth_gateway(make(**settings_kwargs, **extra), session_factory=object())


@pytest.mark.parametrize("settings_kwargs", [LOCAL, {"auth_provider": "local"}], ids=["self_host", "cloud-local"])
def test_api_gateway_local_accepts_a_32_byte_secret_key_and_hides_it(settings_kwargs):
    settings = make(**settings_kwargs, secret_key=GOOD_KEY)
    assert build_auth_gateway(settings, session_factory=object()).provider == "local"
    assert GOOD_KEY not in repr(settings)


@requires_workos
def test_api_gateway_workos_does_not_need_a_secret_key():
    assert build_auth_gateway(make()).provider == "workos"


def test_secret_key_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", GOOD_KEY)
    assert make(**LOCAL).secret_key.get_secret_value() == GOOD_KEY


def test_cloud_boots_without_a_secret_key_in_every_environment():
    for environment in ("development", "staging", "production"):
        extra = {**PROXY, "workos_api_key": "sk_test_x", "workos_client_id": "client_x"} if environment == "production" else {}
        assert make(environment=environment, **extra).secret_key is None


# -- AUTH_PROVIDER=oidc (ee/auth, T12) --------------------------------------------------------------------------
OIDC = {
    "deployment_mode": "self_host", "billing_provider": "none", "auth_provider": "oidc", "bootstrap_admin_email": "a@example.com",
    "secret_key": GOOD_KEY, "oidc_issuer": "https://idp.example.com", "oidc_client_id": "client-1",
    "oidc_client_secret": "shh", "oidc_redirect_uri": "https://app.example.com/api/auth/callback",
}


def _license(monkeypatch, *, days_to_expiry: int, features=("sso",)) -> str:
    import base64
    import json
    from datetime import UTC, datetime, timedelta

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    import ee.license.verify as verify_module

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    key = Ed25519PrivateKey.generate()
    raw_key = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setattr(verify_module, "PUBLIC_KEYS", [base64.b64encode(raw_key).decode()])
    today = datetime.now(UTC).date()
    raw = json.dumps({"v": 1, "license_id": "lic_t", "customer": "ACME", "issued_at": "2026-01-01",
                      "expires_at": (today + timedelta(days=days_to_expiry)).isoformat(), "max_active_users": 10,
                      "features": list(features), "instance_id": None}, separators=(",", ":")).encode()
    return f"ARQV1.{b64(raw)}.{b64(key.sign(raw))}"


def test_oidc_settings_load_without_license_or_secrets_in_self_host():
    """Worker, Beat and MCP load Settings with AUTH_PROVIDER=oidc and none of the OIDC secrets."""
    s = make(deployment_mode="self_host", billing_provider="none", auth_provider="oidc", bootstrap_admin_email="a@example.com")
    assert s.auth_provider == "oidc" and s.oidc_issuer is None and s.oidc_scopes == "openid email profile"


@pytest.mark.parametrize("mode", ["cloud"])
def test_oidc_is_refused_outside_self_host(mode):
    with pytest.raises(ValidationError, match="AUTH_PROVIDER=oidc requires DEPLOYMENT_MODE=self_host"):
        make(deployment_mode=mode, auth_provider="oidc")


def test_oidc_client_secret_is_hidden():
    assert "shh" not in repr(make(**OIDC))


@pytest.mark.parametrize("license_kwargs", [
    {"days_to_expiry": 100, "features": ("audit_panel",)},   # licença válida sem a feature sso
    {"days_to_expiry": -40},                                 # vencida além da carência de 30 dias
], ids=["sem-sso", "vencida-alem-da-carencia"])
def test_oidc_boot_refuses_license_without_sso_or_expired(monkeypatch, license_kwargs):
    settings = make(**OIDC, enterprise_license=_license(monkeypatch, **license_kwargs))
    with pytest.raises(RuntimeError, match="ENTERPRISE_LICENSE with the `sso` feature"):
        build_auth_gateway(settings, session_factory=object())


def test_oidc_boot_refuses_without_license():
    with pytest.raises(RuntimeError, match=r"ENTERPRISE_LICENSE with the `sso` feature \(license state: absent\)"):
        build_auth_gateway(make(**OIDC), session_factory=object())


@pytest.mark.parametrize("missing", ["oidc_issuer", "oidc_client_id", "oidc_client_secret", "oidc_redirect_uri"])
def test_oidc_boot_requires_issuer_client_and_redirect(monkeypatch, missing):
    settings = make(**{**OIDC, missing: None}, enterprise_license=_license(monkeypatch, days_to_expiry=100))
    with pytest.raises(RuntimeError, match=missing.upper()):
        build_auth_gateway(settings, session_factory=object())
