from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.ingestion.service import DiscoveredDocument
from app.knowledge.questions import AIProviderRateLimited


def test_exhausted_embedding_rate_limit_rolls_back_and_marks_job_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Celery boundary must retain the prior committed snapshot on a 429."""
    from app.ingestion import tasks
    from app.library import manual_sync

    monkeypatch.setattr(manual_sync, "update_progress", lambda *_, **__: None)
    monkeypatch.setattr(manual_sync, "scoped_documents", lambda _s, _j, docs, *_: docs)

    organization_id, workspace_folder_id, source_id, job_id = (uuid4() for _ in range(4))
    run_token = "active-run-token"
    job = SimpleNamespace(
        id=job_id,
        organization_id=organization_id,
        workspace_folder_id=workspace_folder_id,
        run_token=run_token,
    )
    folder = SimpleNamespace(id=workspace_folder_id, organization_id=organization_id, source_id=source_id)
    source = SimpleNamespace(
        id=source_id,
        organization_id=organization_id,
        encrypted_credentials="ciphertext",
        status="connected",
        last_synced_at=None,
    )
    selection = SimpleNamespace(kind="all_accessible", external_folder_id="")

    class FakeSession:
        def __init__(self) -> None:
            self.commit_calls = 0
            self.rollback_calls = 0
            self.scalar_values = iter([folder, source])
            self.scalars_calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def commit(self) -> None:
            self.commit_calls += 1

        def rollback(self) -> None:
            self.rollback_calls += 1

        def refresh(self, _: object) -> None:
            return None

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        def scalar(self, _: object):
            return next(self.scalar_values)

        def scalars(self, _: object):
            self.scalars_calls += 1
            return [selection] if self.scalars_calls == 1 else []

    session = FakeSession()

    failed: list[tuple[object, str, str]] = []
    released: list[tuple[object, str]] = []

    class FakeIngestionService:

        def __init__(self, _: FakeSession) -> None:
            return None

        def claim(self, *, job_id: object):
            assert job_id == job.id
            return job

        def apply_reconciliation(self, **_: object):
            return job

        def fail(self, *, job_id: object, error_code: str, expected_run_token: str):
            failed.append((job_id, error_code, expected_run_token))
            return job

        def release_for_retry(self, *, job_id: object, expected_run_token: str):
            released.append((job_id, expected_run_token))
            return job

    class FakeDriveProvider:
        def __init__(self, *_: object, **__: object) -> None:
            return None

        def discover(self, **_: object) -> list[DiscoveredDocument]:
            return [
                DiscoveredDocument(
                    external_file_id="file-1",
                    name="Brief",
                    mime_type="application/vnd.google-apps.document",
                    source_url="https://drive.example.test/file-1",
                    text="Approved scope",
                )
            ]

        def folders(self, **_: object) -> list[object]:
            return []

    class RateLimitedEmbeddingService:
        def __init__(self, *_: object) -> None:
            return None

        def embed_workspace(self, **_: object) -> int:
            raise AIProviderRateLimited(None)

    settings = SimpleNamespace(
        google_oauth_client_id=None,
        google_oauth_client_secret=None,
        google_oauth_redirect_uri=None,
        google_token_encryption_key=None,
        openai_api_key=None, openai_base_url=None,
    )
    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    monkeypatch.setattr(tasks, "build_engine", lambda _: object())
    monkeypatch.setattr(tasks, "build_session_factory", lambda _: lambda: session)
    monkeypatch.setattr(tasks, "IngestionService", FakeIngestionService)
    monkeypatch.setattr(tasks, "IntegrationRegistry", lambda settings: SimpleNamespace(get=lambda provider, **context: FakeDriveProvider()))
    monkeypatch.setattr(tasks, "EmbeddingService", RateLimitedEmbeddingService)
    monkeypatch.setattr(tasks.reconcile_workspace_folder, "max_retries", 0)

    result = tasks.reconcile_workspace_folder.apply(args=[str(job_id)], throw=True)

    assert result.successful()
    assert session.rollback_calls == 1
    assert released == []
    assert failed == [(job_id, "embedding_failed", run_token)]
    # The embedding stage no longer commits the pending document transaction.
    assert session.commit_calls == 5


def _run_remote_fault(monkeypatch, error, max_retries):
    """The Celery boundary must retain the prior committed snapshot on a 429."""
    from app.ingestion import tasks
    from app.library import manual_sync

    monkeypatch.setattr(manual_sync, "update_progress", lambda *_, **__: None)
    monkeypatch.setattr(manual_sync, "scoped_documents", lambda _s, _j, docs, *_: docs)

    organization_id, workspace_folder_id, source_id, job_id = (uuid4() for _ in range(4))
    run_token = "active-run-token"
    job = SimpleNamespace(
        id=job_id,
        organization_id=organization_id,
        workspace_folder_id=workspace_folder_id,
        run_token=run_token,
    )
    folder = SimpleNamespace(id=workspace_folder_id, organization_id=organization_id, source_id=source_id)
    source = SimpleNamespace(
        id=source_id,
        organization_id=organization_id,
        encrypted_credentials="ciphertext",
        status="connected",
        last_synced_at=None,
    )
    selection = SimpleNamespace(kind="all_accessible", external_folder_id="")

    class FakeSession:
        def __init__(self) -> None:
            self.commit_calls = 0
            self.rollback_calls = 0
            self.scalar_values = iter([folder, source])
            self.scalars_calls = 0

        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def commit(self) -> None:
            self.commit_calls += 1

        def rollback(self) -> None:
            self.rollback_calls += 1

        def refresh(self, _: object) -> None:
            return None

        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

        def scalar(self, _: object):
            return next(self.scalar_values)

        def scalars(self, _: object):
            self.scalars_calls += 1
            return [selection] if self.scalars_calls == 1 else []

    session = FakeSession()

    failed: list[tuple[object, str, str]] = []
    released: list[tuple[object, str]] = []

    class FakeIngestionService:

        def __init__(self, _: FakeSession) -> None:
            return None

        def claim(self, *, job_id: object):
            assert job_id == job.id
            return job

        def apply_reconciliation(self, **_: object):
            return job

        def fail(self, *, job_id: object, error_code: str, expected_run_token: str):
            failed.append((job_id, error_code, expected_run_token))
            return job

        def release_for_retry(self, *, job_id: object, expected_run_token: str):
            released.append((job_id, expected_run_token))
            return job

    class FakeDriveProvider:
        def __init__(self, *_: object, **__: object) -> None:
            return None

        def discover(self, **kwargs) -> list[DiscoveredDocument]:
            from app.integrations.base import ProviderNotConfigured
            from app.integrations.errors import SourceRemoteUnauthorized
            from app.integrations.http import RemoteThrottled
            assert "known_documents" in kwargs
            if isinstance(error, (RemoteThrottled, SourceRemoteUnauthorized, ProviderNotConfigured)):
                raise error
            return [
                DiscoveredDocument(
                    external_file_id="file-1",
                    name="Brief",
                    mime_type="application/vnd.google-apps.document",
                    source_url="https://drive.example.test/file-1",
                    text="Approved scope",
                )
            ]

        def folders(self, **_: object) -> list[object]:
            return []

    class RateLimitedEmbeddingService:
        def __init__(self, *_: object) -> None:
            return None

        def embed_workspace(self, **_: object) -> int:
            raise error

    settings = SimpleNamespace(
        google_oauth_client_id=None,
        google_oauth_client_secret=None,
        google_oauth_redirect_uri=None,
        google_token_encryption_key=None,
        openai_api_key=None, openai_base_url=None,
    )
    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    monkeypatch.setattr(tasks, "build_engine", lambda _: object())
    monkeypatch.setattr(tasks, "build_session_factory", lambda _: lambda: session)
    monkeypatch.setattr(tasks, "IngestionService", FakeIngestionService)
    monkeypatch.setattr(tasks, "IntegrationRegistry", lambda settings: SimpleNamespace(get=lambda provider, **context: FakeDriveProvider()))
    monkeypatch.setattr(tasks, "EmbeddingService", RateLimitedEmbeddingService)
    monkeypatch.setattr(tasks.reconcile_workspace_folder, "max_retries", max_retries)

    def retry(**kwargs):
        from celery.exceptions import Retry
        raise Retry(when=kwargs["countdown"])

    monkeypatch.setattr(tasks.reconcile_workspace_folder, "retry", retry)
    result = tasks.reconcile_workspace_folder.apply(args=[str(job_id)], throw=False)

    return result, session, failed, released, source


@pytest.mark.parametrize("retries", [0, 3])
def test_remote_throttling_keeps_source_connected(monkeypatch, retries):
    from celery.exceptions import Retry

    from app.integrations.http import RemoteThrottled
    result, session, failed, released, source = _run_remote_fault(monkeypatch, RemoteThrottled(70), retries)
    assert source.status == "connected"
    assert session.rollback_calls == 1
    if retries == 0:
        assert result.successful() and failed[0][1] == "source_rate_limited" and not released
    else:
        assert isinstance(result.result, Retry) and result.result.when == 70
        assert released and not failed


def test_persistent_source_unauthorized_still_requires_reauth(monkeypatch):
    from app.integrations.errors import SourceRemoteUnauthorized
    result, _session, failed, released, source = _run_remote_fault(monkeypatch, SourceRemoteUnauthorized(), 0)
    assert result.successful() and source.status == "reauth_required"
    assert failed[0][1] == "source_reauth_required" and not released


def test_embedding_provider_auth_failure_fails_fast_without_retries(monkeypatch):
    """A rejected API key (401/403) is not transient: no backoff retries, job fails at once."""
    from app.knowledge.questions import AIProviderAuthError
    result, session, failed, released, _source = _run_remote_fault(monkeypatch, AIProviderAuthError(401), 3)
    assert result.successful()
    assert failed[0][1] == "embedding_failed" and not released
    assert session.rollback_calls == 1


def test_openai_post_maps_401_and_403_to_auth_error(monkeypatch):
    import httpx

    from app.knowledge.questions import (
        AIProviderAuthError,
        AIProviderRateLimited,
        OpenAIQuestionProvider,
    )

    def provider_with(status):
        monkeypatch.setattr(
            "app.knowledge.questions.httpx.post",
            lambda *_, **__: httpx.Response(status, request=httpx.Request("POST", "https://api.openai.com/v1/embeddings")),
        )
        return OpenAIQuestionProvider("sk-test")

    for status in (401, 403):
        with pytest.raises(AIProviderAuthError):
            provider_with(status)._post("/v1/embeddings", {"input": ["x"]})
    with pytest.raises(AIProviderRateLimited):
        provider_with(429)._post("/v1/embeddings", {"input": ["x"]})
    with pytest.raises(Exception) as excinfo:
        provider_with(500)._post("/v1/embeddings", {"input": ["x"]})
    assert not isinstance(excinfo.value, AIProviderAuthError)


def test_legacy_clickup_provider_fails_the_job_without_retrying(monkeypatch):
    """A `clickup` source left in the database has no adapter any more: no retry loop, no crash."""
    from app.integrations.base import ProviderNotConfigured
    result, _session, failed, released, source = _run_remote_fault(
        monkeypatch, ProviderNotConfigured("integration provider is not configured: clickup"), 3)
    assert result.successful() and source.status == "connected"
    assert failed[0][1] == "provider_unavailable" and not released
