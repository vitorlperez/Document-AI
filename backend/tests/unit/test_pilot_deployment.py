import importlib

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from tests.cloud_sdk_marks import requires_workos


def _options_request(monkeypatch: pytest.MonkeyPatch, origin: str):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://test:test@localhost/test")
    main = importlib.import_module("app.main")
    app = main.create_app(
        Settings(
            database_url="postgresql+psycopg://test:test@localhost/test",
            environment="production",
            workos_api_key="sk_test_unit_only_value",
            workos_client_id="client_unit_only_value",
            auth_proxy_secret="test-only-proxy-secret-at-least-32-chars",
            auth_trusted_proxy_cidrs="127.0.0.1/32",
            public_app_url="https://app.example.com",
        )
    )
    with TestClient(app) as client:
        return client.options(
            "/health/live",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
            },
        )


@requires_workos
def test_pilot_api_allows_only_configured_browser_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _options_request(monkeypatch, "https://app.example.com")

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "https://app.example.com"
    assert response.headers["access-control-allow-credentials"] == "true"


@requires_workos
def test_pilot_api_rejects_other_browser_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _options_request(monkeypatch, "https://untrusted.example.com")

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
