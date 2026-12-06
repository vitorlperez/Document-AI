"""HybridRetriever on real PostgreSQL: pgvector top-K, tenant boundary and Space (folder grant) boundary."""
import logging
import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Integer, cast, create_engine, select, update
from sqlalchemy.orm import Session, sessionmaker

import app.audit_usage.models
import app.automations.models
import app.notifications.models  # noqa: F401
from app.access.models import ALL_SCOPES
from app.access.principal import Principal
from app.access.scope import ScopedAccess
from app.audit_usage.models import UsageRecord
from app.audit_usage.service import UsageService
from app.core.models import Base
from app.core.scoping import OrganizationScope
from app.core.vector import EMBEDDING_DIMENSIONS
from app.knowledge import hybrid
from app.knowledge.hybrid import HybridRetriever
from app.knowledge.models import Document, DocumentChunk
from app.knowledge.questions import EMBEDDING_MODEL
from app.knowledge.retrieval import RetrievalService
from app.library.service import LibraryService
from app.organizations.models import Organization
from tests.access_helpers import seed_tenant
from tests.fts_helpers import install_fts_schema, uninstall_fts_schema
from tests.integration.test_pgvector_search import engine  # noqa: F401
from tests.space_node_helpers import Tree

pytestmark = pytest.mark.postgres


def vec(axis: int) -> list[float]:
    return [1.0 if index == axis else 0.0 for index in range(EMBEDDING_DIMENSIONS)]


class Embedder:
    def __init__(self, vector):
        self.vector = vector

    def embed(self, *, texts):
        return [self.vector]


class FreeMeter:
    def charge(self, *, scope, tokens):
        return None


def test_semantic_side_finds_by_meaning_and_never_crosses_tenants(engine):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    a = seed_tenant(factory, "A", "texto sem relação")
    b = seed_tenant(factory, "B", "texto de B")
    with factory.begin() as session:
        session.execute(update(DocumentChunk).where(DocumentChunk.document_id == a.document_id).values(embedding=vec(0)))
        session.execute(update(DocumentChunk).where(DocumentChunk.document_id == b.document_id).values(embedding=vec(0)))
    with factory() as session:
        principal = Principal(a.organization_id, a.user_id, "api_key", ALL_SCOPES)
        selection = ScopedAccess(session, principal).selection(None)
        retriever = HybridRetriever(session, Embedder(vec(0)), meter=FreeMeter())
        hits = retriever.search(scope=principal.scope, user_id=a.user_id, query="outra coisa", selection=selection)
        assert [hit.document_id for hit in hits] == [a.document_id]  # no word in common: semantic only, tenant A only
        lexical = RetrievalService(session).search(
            scope=principal.scope, user_id=a.user_id, query="outra coisa", selection=selection)
        assert lexical == []
        orthogonal = HybridRetriever(session, Embedder(vec(1)), meter=FreeMeter())
        assert orthogonal.search(scope=principal.scope, user_id=a.user_id, query="outra coisa", selection=selection) == []


@pytest.fixture()
def session(test_database_url):
    database_engine = create_engine(test_database_url)
    Base.metadata.drop_all(database_engine)
    Base.metadata.create_all(database_engine)
    with database_engine.begin() as connection:
        install_fts_schema(connection)
    database: Session = sessionmaker(bind=database_engine, expire_on_commit=False)()
    yield database
    database.rollback()
    database.close()
    Base.metadata.drop_all(database_engine)
    with database_engine.begin() as connection:
        uninstall_fts_schema(connection)
    database_engine.dispose()


def test_semantic_side_respects_space_folder_grants(session):
    tree = Tree(session)
    tree.grant(session, "rh", tree.y2026)
    session.execute(update(DocumentChunk).values(embedding=vec(0)))
    session.flush()
    service, user = LibraryService(session), tree.world.users["bruno"]
    selection = service.resolve_question_selection(
        scope=tree.scope, user_id=user, providers=["google_drive"], mentions=[])
    retriever = HybridRetriever(session, Embedder(vec(0)), meter=FreeMeter())
    hits = retriever.search(scope=tree.scope, user_id=user, query="algo sem palavra em comum", selection=selection)
    titles = {hit.title for hit in hits}  # the seed world also holds files of bruno's own Spaces (rh, politicas)
    assert "c2026.pdf" in titles and not titles & {"balanco.pdf", "solto.pdf"}  # ungranted files match by vector too
    outsider = service.resolve_question_selection(
        scope=tree.scope, user_id=tree.world.users["daniel"], providers=["google_drive"], mentions=[])
    outside = retriever.search(
        scope=tree.scope, user_id=tree.world.users["daniel"], query="algo sem palavra em comum", selection=outsider)
    assert not {hit.title for hit in outside} & {"c2026.pdf", "balanco.pdf", "solto.pdf"}  # nothing from the tree


def _quota_tenant(factory, *, read_only: bool = False):
    """Tenant with a lexical doc ("aluguel") and a semantic-only doc, both embedded on axis 0."""
    tenant = seed_tenant(factory, "Q", "contrato de aluguel mensal")
    with factory.begin() as session:
        session.execute(update(DocumentChunk).values(embedding=vec(0)))
        days = timedelta(days=-5) if read_only else timedelta(days=5)
        values = {"trial_ends_at": datetime.now(UTC) + days}
        if read_only:
            values["entitlement_source"] = "trial"
        session.execute(update(Organization).where(Organization.id == tenant.organization_id).values(**values))
    return tenant


def _hybrid_search(factory, tenant, query, *, rollback_after=True):
    with factory() as session:
        principal = Principal(tenant.organization_id, tenant.user_id, "api_key", ALL_SCOPES)
        selection = ScopedAccess(session, principal).selection(None)
        hits = HybridRetriever(session, Embedder(vec(0))).search(  # default meter: the real TransactionalUsageMeter
            scope=principal.scope, user_id=tenant.user_id, query=query, selection=selection)
        if rollback_after:
            session.rollback()  # like the MCP session, which never commits
        return hits


def test_real_meter_commits_in_its_own_transaction_even_if_the_main_session_rolls_back(engine):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    tenant = _quota_tenant(factory)
    with factory.begin() as session:  # a second, semantic-only document
        from tests.integration.test_hybrid_postgres import _semantic_only_doc
        _semantic_only_doc(session, tenant)
    hits = _hybrid_search(factory, tenant, "aluguel")
    assert len(hits) == 2  # lexical + semantic-only: the semantic side answered
    with factory() as session:
        charged = session.scalar(select(UsageRecord.quantity).where(
            UsageRecord.organization_id == tenant.organization_id, UsageRecord.metric == "embedding_tokens"))
    assert charged and charged > 0


def _semantic_only_doc(session, tenant):
    document = Document(
        organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id, external_file_id="sem",
        name="sem.pdf", mime_type="application/pdf", source_url="https://x.test/sem", content_hash="d" * 64,
        processing_version="v1", index_status="indexed")
    session.add(document)
    session.flush()
    session.add(DocumentChunk(
        organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id, document_id=document.id,
        position=0, text="locação residencial", search_text="locação residencial", embedding=vec(0),
        embedding_model=EMBEDDING_MODEL))


def test_read_only_organization_still_searches_lexically(engine, cloud_mode):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    tenant = _quota_tenant(factory, read_only=True)
    with factory.begin() as session:
        _semantic_only_doc(session, tenant)
    hits = _hybrid_search(factory, tenant, "aluguel")
    assert [hit.document_id for hit in hits] == [tenant.document_id]  # quota refused: lexical only, no error
    with factory() as session:
        assert session.scalar(select(UsageRecord.quantity).where(UsageRecord.organization_id == tenant.organization_id)) is None


def test_self_host_has_no_read_only_so_an_expired_trial_still_searches_semantically(engine, self_host_mode):  # noqa: F811
    """Contraparte do teste acima: self_host é community (sem trial nem somente-leitura), então a cota nunca recusa."""
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    tenant = _quota_tenant(factory, read_only=True)  # a mesma organização com trial vencido
    with factory.begin() as session:
        _semantic_only_doc(session, tenant)
    hits = _hybrid_search(factory, tenant, "aluguel")
    with factory() as session:
        semantic_id = session.scalar(select(Document.id).where(
            Document.organization_id == tenant.organization_id, Document.external_file_id == "sem"))
        charged = session.scalar(select(UsageRecord.quantity).where(
            UsageRecord.organization_id == tenant.organization_id, UsageRecord.metric == "embedding_tokens"))
    assert {hit.document_id for hit in hits} == {tenant.document_id, semantic_id}  # lexical + semantic-only
    assert len(hits) == 2
    assert charged and charged > 0  # o meter real cobrou: o lado semântico respondeu de fato


def test_quota_row_held_by_another_transaction_falls_back_to_lexical_fast(engine):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    tenant = _quota_tenant(factory)
    with factory.begin() as session:
        _semantic_only_doc(session, tenant)
    scope = OrganizationScope(tenant.organization_id)
    with factory() as session:  # the month row must exist so the holder takes a real FOR UPDATE lock
        UsageService(session).check_and_record(scope=scope, metric="embedding_tokens", increment=1)
        session.commit()
    holder = factory()
    UsageService(holder).check_and_record(scope=scope, metric="embedding_tokens", increment=1)  # like chat/sync mid-request
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append
    hybrid.logger.addHandler(handler)
    try:
        started = time.monotonic()
        hits = _hybrid_search(factory, tenant, "aluguel")
        elapsed = time.monotonic() - started
    finally:
        hybrid.logger.removeHandler(handler)
        holder.rollback()
        holder.close()
    assert elapsed < 1.0, elapsed
    assert [hit.document_id for hit in hits] == [tenant.document_id]  # lexical only, no 500
    assert [record.getMessage() for record in records] == ["search_hybrid_fallback reason=OperationalError"]


def test_vector_query_failure_falls_back_without_poisoning_the_session(engine):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    tenant = _quota_tenant(factory)
    with factory.begin() as session:
        _semantic_only_doc(session, tenant)

    class Broken:
        def top(self, session, *, filters, question_embedding, limit):
            session.execute(select(DocumentChunk.id).where(cast(DocumentChunk.text, Integer) > 0))
            return {}

    with factory() as session:
        principal = Principal(tenant.organization_id, tenant.user_id, "api_key", ALL_SCOPES)
        selection = ScopedAccess(session, principal).selection(None)
        retriever = HybridRetriever(session, Embedder(vec(0)), similarity=Broken(), meter=FreeMeter())
        hits = retriever.search(scope=principal.scope, user_id=tenant.user_id, query="aluguel", selection=selection)
        assert [hit.document_id for hit in hits] == [tenant.document_id]
        assert session.execute(select(DocumentChunk.id).limit(1)).first() is not None  # session still usable


def test_concurrent_searches_on_a_saturated_main_pool_all_return_fast(engine):  # noqa: F811
    """N searches hold all N main-pool connections while charging; the meter must not need a second one."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    seeding = sessionmaker(bind=engine, expire_on_commit=False)
    tenant = _quota_tenant(seeding)
    with seeding.begin() as session:
        _semantic_only_doc(session, tenant)
    workers = 4
    small = create_engine(engine.url, pool_size=workers, max_overflow=0, pool_timeout=5)  # the "main" pool
    factory = sessionmaker(bind=small, expire_on_commit=False)
    barrier = Barrier(workers)

    def one_search(_):
        with factory() as session:
            session.execute(select(1))  # holds a main-pool connection, like every request
            barrier.wait(timeout=5)  # all N connections are now taken
            principal = Principal(tenant.organization_id, tenant.user_id, "api_key", ALL_SCOPES)
            selection = ScopedAccess(session, principal).selection(None)
            hits = HybridRetriever(session, Embedder(vec(0))).search(
                scope=principal.scope, user_id=tenant.user_id, query="aluguel", selection=selection)
            return {hit.document_id for hit in hits}

    try:
        started = time.monotonic()
        with ThreadPoolExecutor(workers) as pool:
            results = list(pool.map(one_search, range(workers)))
        elapsed = time.monotonic() - started
    finally:
        small.dispose()
    assert elapsed < 2.0, elapsed
    assert all(tenant.document_id in found for found in results)  # lexical at least; hybrid when the charge got through
