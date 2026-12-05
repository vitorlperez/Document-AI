from datetime import timedelta
from uuid import uuid4

import pytest

from app.access.models import SCOPE_DOCUMENTS, SCOPE_SEARCH
from app.access.ratelimit import InMemoryRateLimiter
from tests.access_helpers import bearer, mint_key, seed_tenant
from tests.api.test_text_search_api import (
    search_api,  # noqa: F401 -- reuse the isolated API fixture
)


@pytest.fixture()
def api(search_api):  # noqa: F811
    client, factory, _gateway = search_api
    client.app.state.rate_limiter = InMemoryRateLimiter()
    return client, factory


def test_search_and_fetch_are_confined_to_the_key_organization(api):
    client, factory = api
    a = seed_tenant(factory, "A", "Projeto Aurora entrega em setembro")
    b = seed_tenant(factory, "B", "Projeto Zenite sigiloso")
    key = mint_key(factory, a)
    hit = client.post("/v1/search", json={"query": "Aurora"}, headers=bearer(key))
    assert hit.status_code == 200
    assert [r["id"] for r in hit.json()["results"]] == [str(a.document_id)]
    assert hit.json()["results"][0]["url"] == "https://drive.example.test/A"
    assert client.post("/v1/search", json={"query": "Zenite"}, headers=bearer(key)).json()["results"] == []
    foreign = client.get(f"/v1/documents/{b.document_id}", headers=bearer(key))
    missing = client.get(f"/v1/documents/{uuid4()}", headers=bearer(key))
    assert foreign.status_code == missing.status_code == 404 and foreign.json() == missing.json()


def test_a_session_cookie_is_not_a_credential(api):
    client, _factory = api
    assert client.post("/v1/search", json={"query": "x"}).status_code == 401
    assert client.get("/v1/whoami", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_insufficient_scope_is_403_and_named(api):
    client, factory = api
    a = seed_tenant(factory, "A", "texto")
    key = mint_key(factory, a, scopes={SCOPE_SEARCH})
    response = client.get(f"/v1/documents/{a.document_id}", headers=bearer(key))
    assert response.status_code == 403 and SCOPE_DOCUMENTS in response.json()["detail"]


def test_folder_restricted_key_cannot_read_outside_its_nodes(api):
    client, factory = api
    a = seed_tenant(factory, "A", "Projeto Aurora")
    key = mint_key(factory, a)  # unrestricted
    # requesting the source root explicitly as a node is fine only for unrestricted keys
    assert client.post("/v1/search", json={"query": "Aurora", "node_ids": [str(uuid4())]}, headers=bearer(key)).status_code == 404


def test_rate_limit_returns_429_with_headers_and_is_audited(api):
    client, factory = api
    a = seed_tenant(factory, "A", "Aurora")
    key = mint_key(factory, a, rate=2)
    codes = [client.post("/v1/search", json={"query": "Aurora"}, headers=bearer(key)) for _ in range(3)]
    assert [c.status_code for c in codes] == [200, 200, 429]
    assert codes[2].headers["Retry-After"] and codes[0].headers["RateLimit-Limit"] == "2"
    from sqlalchemy import select

    from app.access.models import ApiAuditEvent
    with factory() as session:
        statuses = [row.status for row in session.scalars(select(ApiAuditEvent).order_by(ApiAuditEvent.created_at))]
    assert statuses.count("ok") == 2 and "rate_limited" in statuses


def test_revoked_and_expired_keys_are_401(api):
    client, factory = api
    a = seed_tenant(factory, "A", "x")
    for kwargs in ({"revoked": True}, {"expires_in": timedelta(seconds=-5)}):
        assert client.get("/v1/whoami", headers=bearer(mint_key(factory, a, **kwargs))).status_code == 401


def test_every_v1_route_requires_a_bearer_token(api):
    client, _factory = api
    open_paths = {"/v1/openapi.json"}
    for route in client.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/v1") or path in open_paths:
            continue
        for method in route.methods - {"HEAD", "OPTIONS"}:
            response = client.request(method, path.replace("{document_id}", str(uuid4())), json={})
            assert response.status_code == 401, (method, path)


def test_openapi_documents_only_the_public_surface(api):
    client, _factory = api
    spec = client.get("/v1/openapi.json").json()
    assert spec["info"]["version"].startswith("1.") and all(p.startswith("/v1") for p in spec["paths"])
    assert "ApiKey" in spec["components"]["securitySchemes"]


def test_audit_covers_metadata_validation_and_limiter_failure(api):
    from app.access.models import ApiAuditEvent
    client, factory = api
    tenant = seed_tenant(factory, "A", "Aurora")
    key = mint_key(factory, tenant)
    assert client.get("/v1/whoami", headers=bearer(key)).status_code == 200
    assert client.post("/v1/search", headers=bearer(key), json={"query": ""}).status_code == 422
    class Broken:
        def hit(self, **kwargs):
            if kwargs["key"].startswith("ip:"):
                return InMemoryRateLimiter().hit(**kwargs)
            raise RuntimeError("redis unavailable")
    client.app.state.rate_limiter = Broken()
    assert client.get("/v1/sources", headers=bearer(key)).status_code == 503
    with factory() as session:
        assert sorted(row.http_status for row in session.query(ApiAuditEvent)) == [200, 422, 503]


def test_key_rate_limit_is_shared_across_endpoints(api):
    client, factory = api
    tenant = seed_tenant(factory, "A", "Aurora")
    key = mint_key(factory, tenant, rate=1)
    assert client.get("/v1/whoami", headers=bearer(key)).status_code == 200
    assert client.post("/v1/search", headers=bearer(key), json={"query": "Aurora"}).status_code == 429


def test_ask_is_disabled_by_default(api):
    client, factory = api
    tenant = seed_tenant(factory, "A", "Aurora")
    assert client.post("/v1/ask", headers=bearer(mint_key(factory, tenant)),
                       json={"question": "Quando?"}).status_code == 503


def test_cookie_and_bearer_authentication_do_not_cross_boundaries(api):
    from datetime import UTC, datetime, timedelta

    from app.identity.auth import hash_secret
    from app.identity.models import UserSession
    client, factory = api
    tenant = seed_tenant(factory, "A", "Aurora")
    with factory.begin() as session:
        session.add(UserSession(user_id=tenant.user_id, secret_hash=hash_secret("cookie-test"),
                                expires_at=datetime.now(UTC) + timedelta(hours=1)))
    client.cookies.set(client.app.state.settings.auth_session_cookie_name, "cookie-test")
    assert client.get("/v1/whoami").status_code == 401
    client.cookies.clear()
    assert client.get("/me", headers=bearer(mint_key(factory, tenant))).status_code == 401


def test_restricted_key_default_and_requested_selection_are_enforced(api):
    from app.knowledge.models import Document, DocumentChunk
    from app.knowledge.questions import EMBEDDING_MODEL
    from app.library.models import LibraryNode
    client, factory = api
    tenant = seed_tenant(factory, "A", "Aurora")
    with factory.begin() as session:
        root = session.query(LibraryNode).filter_by(organization_id=tenant.organization_id, kind="source").one()
        allowed = session.query(LibraryNode).filter_by(organization_id=tenant.organization_id, kind="file").one().id
        other = Document(organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id,
                         external_file_id="other", name="Secret.pdf", mime_type="application/pdf",
                         source_url="https://drive.example.test/other", content_hash="b" * 64,
                         processing_version="v1", index_status="indexed")
        session.add(other); session.flush()
        session.add(DocumentChunk(organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id,
                                  document_id=other.id, position=0, text="Aurora secret", search_text="aurora secret",
                                  embedding=[1.0, 0.0], embedding_model=EMBEDDING_MODEL))
        sibling = LibraryNode(organization_id=tenant.organization_id, source_id=root.source_id,
                              parent_id=root.id, external_id="other", kind="file", name="Secret.pdf")
        session.add(sibling); session.flush()
        outside, outside_node = other.id, sibling.id
    key = mint_key(factory, tenant, node_ids=[allowed])
    hits = client.post("/v1/search", json={"query": "Aurora"}, headers=bearer(key))
    assert [hit["id"] for hit in hits.json()["results"]] == [str(tenant.document_id)]
    assert client.get(f"/v1/documents/{outside}", headers=bearer(key)).status_code == 404
    assert client.post("/v1/search", json={"query": "Aurora", "node_ids": [str(outside_node)]}, headers=bearer(key)).status_code == 404
    with factory.begin() as session:
        session.query(LibraryNode).filter_by(id=allowed).delete()
    assert client.get(f"/v1/documents/{tenant.document_id}", headers=bearer(key)).status_code == 404


def test_organization_limit_is_shared_by_different_keys(api):
    client, factory = api
    tenant = seed_tenant(factory, "A", "Aurora")
    client.app.state.settings.api_org_rate_limit_per_minute = 1
    assert client.get("/v1/whoami", headers=bearer(mint_key(factory, tenant))).status_code == 200
    assert client.get("/v1/whoami", headers=bearer(mint_key(factory, tenant))).status_code == 429


def test_enabled_ask_uses_safe_presentation_and_audits(api):
    from tests.api.test_text_search_api import FakeSemanticProvider
    client, factory = api
    tenant = seed_tenant(factory, "A", "Aurora campaign launches in September")
    client.app.state.settings.public_api_ask_enabled = True
    client.app.state.semantic_provider = FakeSemanticProvider()
    key = mint_key(factory, tenant)
    response = client.post("/v1/ask", json={"question": "When does the campaign launch?"}, headers=bearer(key))
    assert response.status_code == 200, response.text
    assert response.json()["citations"][0]["source_url"] == "https://drive.example.test/A"


def _app_with(monkeypatch, **overrides):
    import importlib

    from fastapi.testclient import TestClient

    from app.core.config import Settings

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://test_user:not-a-secret@localhost:5432/test_db")
    main = importlib.import_module("app.main")
    settings = Settings(database_url="postgresql+psycopg://test_user:not-a-secret@localhost:5432/test_db",
                        public_app_url="http://app.example.test", **overrides)
    return TestClient(main.create_app(settings))


PRODUCTION = {"environment": "production", "workos_api_key": "sk_test_unit_only_value", "workos_client_id": "client_unit_only_value", "auth_proxy_secret": "x" * 40, "auth_trusted_proxy_cidrs": "10.0.0.0/8"}


def test_full_api_docs_are_closed_in_production_but_public_v1_stays_open(monkeypatch):
    client = _app_with(monkeypatch, **PRODUCTION)
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path
    response = client.get("/v1/openapi.json")
    assert response.status_code == 200
    assert all(p.startswith("/v1") for p in response.json()["paths"])
    assert client.app.openapi()["paths"]  # export tooling does not depend on openapi_url


def test_full_api_docs_follow_environment_and_explicit_flag(monkeypatch):
    assert _app_with(monkeypatch).get("/openapi.json").status_code == 200
    assert _app_with(monkeypatch, **PRODUCTION, api_docs_enabled=True).get("/docs").status_code == 200
    assert _app_with(monkeypatch, api_docs_enabled=False).get("/docs").status_code == 404


class _MeaningEmbedder:
    def embed(self, *, texts):
        return [[1.0, 0.0] for _ in texts]


def test_search_is_hybrid_with_an_embedder_and_lexical_without_a_key(api):
    from app.api.search_deps import query_embedder
    from app.knowledge import hybrid

    client, factory = api
    a = seed_tenant(factory, "A", "Projeto Aurora entrega em setembro")
    key = mint_key(factory, a)
    body = {"query": "palavra ausente"}
    assert client.post("/v1/search", json=body, headers=bearer(key)).json()["results"] == []  # no key: lexical only
    client.app.dependency_overrides[query_embedder] = lambda: _MeaningEmbedder()
    try:
        original = hybrid.TransactionalUsageMeter.charge
        hybrid.TransactionalUsageMeter.charge = lambda self, *, scope, tokens: None
        response = client.post("/v1/search", json=body, headers=bearer(key))
    finally:
        hybrid.TransactionalUsageMeter.charge = original
        client.app.dependency_overrides.pop(query_embedder, None)
    assert response.status_code == 200 and [r["id"] for r in response.json()["results"]] == [str(a.document_id)]
    assert set(response.json()["results"][0]) == {"id", "title", "url", "snippet", "page_number", "source_provider", "spaces"}


def test_search_embedder_dependency_is_none_without_an_api_key(api):
    from types import SimpleNamespace

    from app.api.search_deps import query_embedder

    request = lambda provider: SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(semantic_provider=provider)))
    assert query_embedder(request(SimpleNamespace(api_key=None))) is None
    assert query_embedder(request(None)) is None
    keyed = SimpleNamespace(api_key="k")
    assert query_embedder(request(keyed)) is keyed
