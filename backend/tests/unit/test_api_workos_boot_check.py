"""The API refuses to boot in production with AUTH_PROVIDER=workos and no WorkOS keys (ADR-0024)."""

import importlib

import pytest

from app.core.config import Settings
from tests.cloud_sdk_marks import requires_workos

DB = "postgresql+psycopg://test:test@localhost/test"
PROXY = {"auth_proxy_secret": "test-only-proxy-secret-at-least-32-chars", "auth_trusted_proxy_cidrs": "10.0.0.0/8"}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("WORKOS_API_KEY", "WORKOS_CLIENT_ID", "AUTH_PROVIDER", "ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", DB)  # app.main builds a module-level app on import


def create_app(settings: Settings):
    return importlib.import_module("app.main").create_app(settings)


def settings(**kw) -> Settings:
    return Settings(_env_file=None, database_url=DB, environment="production", **PROXY, **kw)


@requires_workos
def test_api_boot_fails_without_workos_keys_in_production():
    with pytest.raises(RuntimeError, match="WORKOS_API_KEY and WORKOS_CLIENT_ID"):
        create_app(settings())


@requires_workos
def test_api_boot_names_only_the_missing_key():
    with pytest.raises(RuntimeError, match="WORKOS_CLIENT_ID") as exc:
        create_app(settings(workos_api_key="sk_test_unit"))
    assert "WORKOS_API_KEY" not in str(exc.value)


@requires_workos
def test_api_boots_in_production_with_workos_keys():
    assert create_app(settings(workos_api_key="sk_test_unit", workos_client_id="client_unit")).state.auth_gateway


@requires_workos
def test_local_auth_skips_the_workos_check():
    assert create_app(settings(auth_provider="local", secret_key="x" * 32)) is not None


@requires_workos
def test_local_auth_without_a_secret_key_fails_the_api_boot():
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        create_app(settings(auth_provider="local"))
