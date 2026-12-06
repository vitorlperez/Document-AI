"""GET /meta/edition: public, secret-free description of the running edition (ADR-0024, T8)."""

import importlib

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from tests.license_helpers import license_key as _license_key
from tests.license_helpers import sign_token

license_key = _license_key  # fixture reexportada pelo nome (um import direto geraria F811 nos parâmetros)

URL = "postgresql+psycopg://test_user:not-a-secret@localhost:5432/test_db"
SECRET_KEY = "api-test-secret-key-0123456789abcdef0123456789"
KEYS = {"mode", "auth_provider", "billing_enabled", "signup", "ee_features"}


def _client(monkeypatch, **overrides) -> TestClient:
    monkeypatch.setenv("DATABASE_URL", URL)
    main = importlib.import_module("app.main")
    settings = Settings(database_url=URL, public_app_url="http://app.example.com", environment="development",
                        workos_api_key="sk_test_x", workos_client_id="client_x", **overrides)
    return TestClient(main.create_app(settings))


def test_cloud_default_reports_workos_and_open_signup(monkeypatch):
    response = _client(monkeypatch).get("/meta/edition")
    assert response.status_code == 200
    assert response.json() == {"mode": "cloud", "auth_provider": "workos", "billing_enabled": False,
                               "signup": "open", "ee_features": []}


def test_cloud_with_stripe_reports_billing_enabled(monkeypatch):
    body = _client(monkeypatch, billing_provider="stripe", stripe_api_key="sk_test_x",
                   stripe_webhook_secret="whsec_x").get("/meta/edition").json()
    assert body["billing_enabled"] is True


def test_unknown_billing_provider_reports_billing_disabled(monkeypatch):
    # build_provider only enables "stripe"; anything else is NoBillingProvider, matching /plans billing_configured
    body = _client(monkeypatch, billing_provider="paddle").get("/meta/edition").json()
    assert body["billing_enabled"] is False


def test_self_host_local_is_invite_only_without_billing(monkeypatch):
    client = _client(monkeypatch, deployment_mode="self_host", auth_provider="local", secret_key=SECRET_KEY,
                     bootstrap_admin_email="first@example.com")
    assert client.get("/meta/edition").json() == {"mode": "self_host", "auth_provider": "local",
                                                  "billing_enabled": False, "signup": "invite_only",
                                                  "ee_features": []}


@pytest.mark.parametrize("overrides", [
    {}, {"deployment_mode": "self_host", "auth_provider": "local", "secret_key": SECRET_KEY,
         "bootstrap_admin_email": "first@example.com"}])
def test_public_without_cookie_or_token_and_no_extra_fields(monkeypatch, overrides):
    client = _client(monkeypatch, **overrides)
    client.cookies.clear()
    response = client.get("/meta/edition")
    assert response.status_code == 200
    assert set(response.json()) == KEYS
    text = response.text.lower()
    for leaked in ("first@example.com", SECRET_KEY, "sk_test_x", "client_x", "app.example.com", "license"):
        assert leaked.lower() not in text


# --- T11: licença válida liga a edição enterprise só em self_host -------------------------------------------------
SELF_HOST = {"deployment_mode": "self_host", "auth_provider": "local", "secret_key": SECRET_KEY,
             "bootstrap_admin_email": "first@example.com"}


def test_self_host_with_valid_license_keeps_mode_and_lists_ee_features(monkeypatch, license_key):
    token = sign_token(license_key, features=("sso", "audit_panel"))
    client = _client(monkeypatch, enterprise_license=token, **SELF_HOST)
    response = client.get("/meta/edition")
    # mode NÃO muda: o frontend trata qualquer valor fora de cloud/self_host como cloud (edition-model.mjs).
    # A edição enterprise aparece só em ee_features não vazio.
    assert response.json() == {"mode": "self_host", "auth_provider": "local", "billing_enabled": False,
                               "signup": "invite_only", "ee_features": ["sso", "audit_panel"]}
    assert set(response.json()) == KEYS
    assert "license" not in response.text.lower() and token not in response.text
    assert client.app.state.edition.mode == "enterprise"


def test_self_host_grace_license_still_lists_ee_features(monkeypatch, license_key):
    client = _client(monkeypatch, enterprise_license=sign_token(license_key, expires_in_days=-10), **SELF_HOST)
    body = client.get("/meta/edition").json()
    assert (body["mode"], body["ee_features"]) == ("self_host", ["sso"])


def test_self_host_license_expired_over_grace_lists_no_ee_features(monkeypatch, license_key):
    client = _client(monkeypatch, enterprise_license=sign_token(license_key, expires_in_days=-31), **SELF_HOST)
    body = client.get("/meta/edition").json()
    assert (body["mode"], body["ee_features"]) == ("self_host", [])


def test_tampered_or_unknown_key_or_garbage_license_is_community_and_boots(monkeypatch, license_key):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    good = sign_token(license_key)
    head, payload, sig = good.split(".")
    forged = f"{head}.{payload[:-2]}AA.{sig}"
    foreign = sign_token(Ed25519PrivateKey.generate())
    for token in (forged, foreign, "garbage", "  "):
        body = _client(monkeypatch, enterprise_license=token, **SELF_HOST).get("/meta/edition").json()
        assert body["mode"] == "self_host" and body["ee_features"] == []


def test_cloud_ignores_license(monkeypatch, license_key):
    client = _client(monkeypatch, enterprise_license=sign_token(license_key))
    body = client.get("/meta/edition").json()
    assert (body["mode"], body["ee_features"]) == ("cloud", [])
    assert client.app.state.edition.mode == "community"


def test_license_never_logged(monkeypatch, license_key):
    import logging

    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    logger = logging.getLogger("document_intelligence.edition")
    handler, previous = Capture(), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    token = sign_token(license_key)
    try:
        _client(monkeypatch, enterprise_license=token, **SELF_HOST)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous)
    text = "\n".join(records)
    assert token not in text and token.split(".")[1] not in text
    assert "edition=enterprise" in text


def test_settings_loads_without_license_env(monkeypatch):
    monkeypatch.delenv("ENTERPRISE_LICENSE", raising=False)
    assert Settings(database_url=URL).enterprise_license is None


def test_self_host_oidc_with_sso_license_reports_oidc(monkeypatch, license_key):
    token = sign_token(license_key, features=("sso",))
    client = _client(monkeypatch, deployment_mode="self_host", auth_provider="oidc", secret_key=SECRET_KEY,
                     bootstrap_admin_email="first@example.com", enterprise_license=token,
                     oidc_issuer="https://idp.example.com", oidc_client_id="c", oidc_client_secret="s",
                     oidc_redirect_uri="https://app.example.com/api/auth/callback")
    body = client.get("/meta/edition").json()
    assert body == {"mode": "self_host", "auth_provider": "oidc", "billing_enabled": False, "signup": "invite_only",
                    "ee_features": ["sso"]}
    assert "idp.example.com" not in client.get("/meta/edition").text  # nenhum detalhe do IdP vaza
