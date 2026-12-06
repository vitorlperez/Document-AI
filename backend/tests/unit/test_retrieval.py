import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.access.principal import Principal
from app.access.scope import ScopedAccess
from app.core.models import Base
from app.knowledge.retrieval import MAX_FETCH_CHARS, RetrievalService
from tests.access_helpers import seed_tenant


@pytest.fixture()
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _ctx(session, tenant):
    principal = Principal(tenant.organization_id, tenant.user_id, "api_key", frozenset())
    return principal, ScopedAccess(session, principal).selection(None)


def test_search_returns_only_the_callers_organization(factory):
    a = seed_tenant(factory, "A", "Projeto Aurora entrega em setembro")
    seed_tenant(factory, "B", "Projeto Zenite sigiloso")
    with factory() as session:
        principal, selection = _ctx(session, a)
        service = RetrievalService(session)
        hits = service.search(scope=principal.scope, user_id=a.user_id, query="Aurora setembro", selection=selection)
        assert [h.document_id for h in hits] == [a.document_id] and hits[0].url.endswith("/A")
        assert service.search(scope=principal.scope, user_id=a.user_id, query="Zenite", selection=selection) == []


def test_fetch_of_a_foreign_document_is_indistinguishable_from_missing(factory):
    a, b = seed_tenant(factory, "A", "a"), seed_tenant(factory, "B", "b")
    with factory() as session:
        principal, selection = _ctx(session, a)
        service = RetrievalService(session)
        assert service.fetch(scope=principal.scope, user_id=a.user_id, document_id=b.document_id, selection=selection) is None


def test_fetch_joins_chunks_and_flags_truncation(factory):
    a = seed_tenant(factory, "A", "x" * (MAX_FETCH_CHARS + 50))
    with factory() as session:
        principal, selection = _ctx(session, a)
        doc = RetrievalService(session).fetch(scope=principal.scope, user_id=a.user_id, document_id=a.document_id, selection=selection)
    assert doc.truncated and len(doc.text) == MAX_FETCH_CHARS and doc.title == "A plano.pdf"


def test_query_without_meaningful_terms_returns_nothing(factory):
    a = seed_tenant(factory, "A", "texto")
    with factory() as session:
        principal, selection = _ctx(session, a)
        assert RetrievalService(session).search(scope=principal.scope, user_id=a.user_id, query="de a o", selection=selection) == []


def _seed_long_document(factory, tenant, pieces: list[str]):
    """Replace the seeded single chunk with several non-overlapping chunks (position order = reading order)."""
    from sqlalchemy import delete

    from app.knowledge.models import DocumentChunk
    from app.knowledge.questions import EMBEDDING_MODEL

    with factory.begin() as session:
        session.execute(delete(DocumentChunk).where(DocumentChunk.document_id == tenant.document_id))
        for position, text in enumerate(pieces):
            session.add(DocumentChunk(
                organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id,
                document_id=tenant.document_id, position=position, text=text, search_text=text.lower(),
                embedding=[1.0, 0.0], embedding_model=EMBEDDING_MODEL,
            ))


def test_fetch_reads_a_document_over_250k_chars_in_pages(factory):
    from app.knowledge.questions import join_overlapping_text

    a = seed_tenant(factory, "A", "x")
    pieces = [chr(ord("a") + index % 26) * 60_000 + f"<{index}>" for index in range(5)]  # ~300k characters
    _seed_long_document(factory, a, pieces)
    expected = ""
    for piece in pieces:
        expected = join_overlapping_text(expected, piece) if expected else piece
    assert len(expected) > 250_000
    collected, offset, calls = "", 0, 0
    with factory() as session:
        principal, selection = _ctx(session, a)
        while offset is not None:
            page = RetrievalService(session).fetch(
                scope=principal.scope, user_id=a.user_id, document_id=a.document_id, selection=selection, offset=offset)
            assert page.offset == offset and page.total_chars == len(expected) and page.content_version == "a" * 64
            assert len(page.text) <= MAX_FETCH_CHARS and page.truncated == (page.next_offset is not None)
            collected, offset, calls = collected + page.text, page.next_offset, calls + 1
    assert calls == -(-len(expected) // MAX_FETCH_CHARS) and calls >= 3 and collected == expected


def test_fetch_offset_at_end_is_empty_and_outside_is_invalid(factory):
    from app.knowledge.retrieval import InvalidOffset

    a = seed_tenant(factory, "A", "12345")
    with factory() as session:
        principal, selection = _ctx(session, a)
        service = RetrievalService(session)
        end = service.fetch(scope=principal.scope, user_id=a.user_id, document_id=a.document_id, selection=selection, offset=5)
        assert end.text == "" and end.next_offset is None and not end.truncated
        for bad in (-1, 6):
            with pytest.raises(InvalidOffset):
                service.fetch(scope=principal.scope, user_id=a.user_id, document_id=a.document_id, selection=selection, offset=bad)
