"""HybridRetriever on real PostgreSQL: pgvector top-K, tenant boundary and Space (folder grant) boundary."""
import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session, sessionmaker

import app.audit_usage.models
import app.automations.models
import app.notifications.models  # noqa: F401
from app.access.models import ALL_SCOPES
from app.access.principal import Principal
from app.access.scope import ScopedAccess
from app.core.models import Base
from app.core.vector import EMBEDDING_DIMENSIONS
from app.knowledge.hybrid import HybridRetriever
from app.knowledge.models import DocumentChunk
from app.knowledge.retrieval import RetrievalService
from app.library.service import LibraryService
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
