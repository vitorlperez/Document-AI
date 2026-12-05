"""Segredo só no boot do componente que o usa; Worker e MCP usam o OPENAI_BASE_URL do Settings."""

import pytest
from celery import signals
from cryptography.fernet import Fernet

from app.core.config import Settings
from app.ingestion import tasks
from app.mcp_server import asgi

DB = "postgresql+psycopg://test_user:not-a-secret@localhost:5432/test_db"
MISSING = "GOOGLE_SA_KEY_ENCRYPTION_KEY is required when robot Drive is enabled"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("DEPLOYMENT_MODE", "GOOGLE_DRIVE_SA_ENABLED", "GOOGLE_SA_KEY_ENCRYPTION_KEY",
                 "ENVIRONMENT", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def make(**overrides) -> Settings:
    return Settings(_env_file=None, database_url=DB, **overrides)


def _create_app(monkeypatch, settings):
    # Importing app.main already boots the module-level app from the environment.
    with monkeypatch.context() as patch:
        patch.setenv("DATABASE_URL", DB)
        patch.setenv("GOOGLE_DRIVE_SA_ENABLED", "false")
        from app.main import create_app
    return create_app(settings)


def test_cloud_settings_loads_without_the_sa_key():
    settings = make()
    assert settings.deployment_mode == "cloud" and settings.google_drive_sa_enabled is True


def test_api_boot_requires_the_sa_key(monkeypatch):
    with pytest.raises(ValueError, match=MISSING):
        _create_app(monkeypatch, make())


@pytest.mark.parametrize("overrides", [
    {"google_drive_sa_enabled": False},
    {"google_sa_key_encryption_key": Fernet.generate_key().decode()},
])
def test_api_boots_when_robots_are_off_or_the_key_is_set(monkeypatch, overrides):
    assert _create_app(monkeypatch, make(**overrides)).state.settings.deployment_mode == "cloud"


def test_worker_boot_stops_without_the_sa_key(monkeypatch):
    monkeypatch.setattr(tasks, "get_settings", make)
    # Through the real signal: Celery swallows ordinary exceptions raised by receivers.
    with pytest.raises(SystemExit, match=MISSING):
        signals.worker_init.send(sender=None)


@pytest.mark.parametrize("overrides", [
    {"google_drive_sa_enabled": False},
    {"google_sa_key_encryption_key": Fernet.generate_key().decode()},
])
def test_worker_boots_when_robots_are_off_or_the_key_is_set(monkeypatch, overrides):
    monkeypatch.setattr(tasks, "get_settings", lambda: make(**overrides))
    responses = signals.worker_init.send(sender=None)
    assert not [result for _, result in responses if isinstance(result, Exception)]


def test_worker_boot_stops_on_invalid_settings_without_printing_values(monkeypatch):
    bad_key = "not-a-fernet-key-do-not-print"
    monkeypatch.setattr(tasks, "get_settings", lambda: make(google_sa_key_encryption_key=bad_key))
    with pytest.raises(SystemExit) as stopped:
        signals.worker_init.send(sender=None)
    assert "validation error for Settings" in str(stopped.value)
    assert bad_key not in str(stopped.value)


def _spy_provider(monkeypatch, module) -> list:
    built = []

    class Spy(module.OpenAIQuestionProvider):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(module, "OpenAIQuestionProvider", Spy)
    return built


def test_worker_embeddings_use_the_settings_base_url(monkeypatch):
    built = _spy_provider(monkeypatch, tasks)
    tasks._embedding_service(None, make(openai_api_key="sk-x", openai_base_url="http://vllm:8000"))
    assert [provider.base_url for provider in built] == ["http://vllm:8000"]


def test_mcp_embedder_uses_the_settings_base_url(monkeypatch):
    built = _spy_provider(monkeypatch, asgi)
    settings = make(openai_api_key="sk-x", openai_base_url="http://vllm:8000",
                    mcp_resource_url="http://localhost:8001/mcp")
    asgi.build_mcp_app(settings, None, None, None)
    assert [provider.base_url for provider in built] == ["http://vllm:8000"]
