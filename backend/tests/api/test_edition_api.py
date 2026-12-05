"""GET /meta/edition: public, secret-free description of the running edition (ADR-0024, T8)."""

import importlib

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings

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
