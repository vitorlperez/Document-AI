"""Exercise the real generated tsvector column, OR ranking and tenant boundaries."""
import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.access.models import ALL_SCOPES
from app.access.principal import Principal
from app.access.scope import ScopedAccess
from app.knowledge.models import Document, DocumentChunk
from app.knowledge.questions import EMBEDDING_MODEL
from app.knowledge.retrieval import RetrievalService
from tests.access_helpers import seed_tenant
from tests.integration.test_pgvector_search import engine  # noqa: F401

pytestmark = pytest.mark.postgres


def test_fts_search_ranks_and_confines_real_postgres(engine):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    a = seed_tenant(factory, "A", "Aurora setembro setembro setembro")
    b = seed_tenant(factory, "B", "Aurora segredo")
    with factory.begin() as session:
        other = Document(organization_id=a.organization_id, workspace_folder_id=a.folder_id,
                         external_file_id="weaker", name="A0 lexical.pdf", mime_type="application/pdf",
                         source_url="https://drive.example.test/weaker", content_hash="b" * 64,
                         processing_version="v1", index_status="indexed")
        session.add(other)
        session.flush()
        session.add(DocumentChunk(organization_id=a.organization_id, workspace_folder_id=a.folder_id,
                                  document_id=other.id, position=0, text="Aurora", search_text="aurora",
                                  embedding=[1.0, 0.0], embedding_model=EMBEDDING_MODEL))
        weaker_id = other.id
    with factory() as session:
        principal = Principal(a.organization_id, a.user_id, "api_key", ALL_SCOPES)
        selection = ScopedAccess(session, principal).selection(None)
        service = RetrievalService(session)
        hits = service.search(scope=principal.scope, user_id=a.user_id,
                              query="Aurora setembro", selection=selection)
        assert [hit.document_id for hit in hits] == [a.document_id, weaker_id]
        assert hits[0].score > hits[1].score > 0 and b.document_id not in {hit.document_id for hit in hits}
        assert service.search(scope=principal.scope, user_id=a.user_id,
                              query="'; drop table x; -- & | :*", selection=selection) == []


def _search(factory, tenant, query):
    with factory() as session:
        principal = Principal(tenant.organization_id, tenant.user_id, "api_key", ALL_SCOPES)
        selection = ScopedAccess(session, principal).selection(None)
        return RetrievalService(session).search(
            scope=principal.scope, user_id=tenant.user_id, query=query, selection=selection)


def test_search_ignores_accents_in_both_directions_and_in_the_snippet(engine):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    text = "x " * 120 + "O relatório de AÇÃO do conselho"
    tenant = seed_tenant(factory, "Acc", text)
    for query in ("relatorio", "relatório", "RELATÓRIO", "acao"):
        hits = _search(factory, tenant, query)
        assert [hit.document_id for hit in hits] == [tenant.document_id], query
    snippet = _search(factory, tenant, "relatorio")[0].snippet
    assert snippet.startswith("…") and "relatório" in snippet  # excerpt centred on the accent-less term
    assert _search(factory, tenant, "relatorios") == []  # no stemming


def test_search_still_finds_chunks_the_backfill_has_not_reached(engine):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    tenant = seed_tenant(factory, "Fallback", "Aurora setembro")
    with engine.begin() as connection:  # a row from before the 0044 trigger: v2 NULL
        connection.execute(text("UPDATE document_chunks SET search_vector_v2 = NULL"))
    assert [hit.document_id for hit in _search(factory, tenant, "aurora")] == [tenant.document_id]
    assert _search(factory, tenant, "'; drop table x; -- & | :*") == []


def test_filters_and_pagination_on_real_postgres(engine):  # noqa: F811
    """provider / modified_after (NULL leaves) narrow lexical + vector sides; list_documents pages by (name, id)."""
    from datetime import UTC, datetime

    from app.knowledge.hybrid import HybridRetriever
    from app.knowledge.retrieval import SearchFilters
    from app.mcp_server import tools

    class Embedder:
        def embed(self, *, texts):
            return [[1.0] + [0.0] * 1535 for _ in texts]

    class FreeMeter:
        def charge(self, *, scope, tokens):
            return None

    factory = sessionmaker(bind=engine, expire_on_commit=False)
    a = seed_tenant(factory, "Flt", "Aurora sem data")
    with factory.begin() as session:
        for index, modified in enumerate((datetime(2026, 6, 1, tzinfo=UTC), datetime(2020, 1, 1, tzinfo=UTC))):
            document = Document(
                organization_id=a.organization_id, workspace_folder_id=a.folder_id, external_file_id=f"f{index}",
                name=f"f{index}.pdf", mime_type="application/pdf", source_url=f"https://drive.example.test/f{index}",
                content_hash="c" * 64, processing_version="v1", index_status="indexed", modified_at=modified)
            session.add(document)
            session.flush()
            session.add(DocumentChunk(
                organization_id=a.organization_id, workspace_folder_id=a.folder_id, document_id=document.id,
                position=0, text="Aurora", search_text="aurora", embedding=[1.0] + [0.0] * 1535,
                embedding_model=EMBEDDING_MODEL))
    principal = Principal(a.organization_id, a.user_id, "mcp", ALL_SCOPES)
    with factory() as session:
        selection = ScopedAccess(session, principal).selection(None)
        retriever = HybridRetriever(session, Embedder(), meter=FreeMeter())

        def search(**filters):
            return retriever.search(scope=principal.scope, user_id=a.user_id, query="Aurora", selection=selection,
                                    filters=SearchFilters(**filters))

        assert len(search()) == 3
        assert [h.title for h in search(modified_after=datetime(2026, 1, 1, tzinfo=UTC))] == ["f0.pdf"]
        assert len(search(provider="google_drive")) == 3 and search(provider="sharepoint") == []
        first = tools.run_list_documents(session, Principal(a.organization_id, a.user_id, "mcp", ALL_SCOPES),
                                         str(a.folder_id))
        assert first["next_cursor"] is None and len(first["documents"]) == 3
        # Order is the database's (collation-dependent, e.g. 'f0.pdf' < 'Flt plano.pdf' in en_US.utf8): never compare
        # with Python's sorted(). The keyset predicate (name > x OR name = x AND id > y) runs in SQL on the same column
        # with the same collation as ORDER BY name, id, so walking pages of 2 must reproduce that exact order.
        from sqlalchemy import select

        sql_order = [row for row in session.execute(
            select(Document.id).where(Document.workspace_folder_id == a.folder_id).order_by(Document.name, Document.id))]
        sql_order = [row[0] for row in sql_order]
        service, walked, after = RetrievalService(session), [], None
        while True:
            items, more = service.list_documents(
                scope=principal.scope, user_id=a.user_id, selection=selection, folder_id=a.folder_id,
                after=after, limit=2)
            walked += [item.document_id for item in items]
            if not more:
                break
            after = (items[-1].title, items[-1].document_id)
        assert walked == sql_order and len(set(walked)) == 3
        assert {d["id"] for d in first["documents"]} == {str(item) for item in walked}
