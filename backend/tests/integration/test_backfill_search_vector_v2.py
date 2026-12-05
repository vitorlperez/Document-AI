import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.knowledge.models import Document, DocumentChunk
from app.knowledge.questions import EMBEDDING_MODEL
from scripts.backfill_search_vector_v2 import backfill
from tests.access_helpers import seed_tenant
from tests.integration.test_pgvector_search import engine  # noqa: F401

pytestmark = pytest.mark.postgres

PENDING = "SELECT count(*) FROM document_chunks WHERE search_vector_v2 IS NULL"


def _seed_pending(engine, count: int):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    tenant = seed_tenant(factory, "Fill", "Relatório base")
    with factory.begin() as session:
        document = session.get(Document, tenant.document_id)
        session.add_all(
            DocumentChunk(organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id,
                          document_id=document.id, position=position, text=f"Ação {position}",
                          search_text=f"ação {position}", embedding=[1.0, 0.0], embedding_model=EMBEDDING_MODEL)
            for position in range(1, count))
    with engine.begin() as connection:  # simula linhas anteriores à 0044: v2 nula
        connection.execute(text("UPDATE document_chunks SET search_vector_v2 = NULL"))


def test_backfill_fills_everything_resumes_and_is_idempotent(engine):  # noqa: F811
    _seed_pending(engine, 5)
    with engine.connect() as connection:
        assert connection.scalar(text(PENDING)) == 5
    assert backfill(engine, batch=1, sleep_seconds=0, max_batches=2) == 2  # para no meio
    with engine.connect() as connection:
        assert connection.scalar(text(PENDING)) == 3
    assert backfill(engine, batch=1, sleep_seconds=0) == 3  # retoma e termina
    assert backfill(engine, batch=1, sleep_seconds=0) == 0
    with engine.connect() as connection:
        assert connection.scalar(text(PENDING)) == 0
        assert connection.scalar(text(
            "SELECT bool_and(search_vector_v2 = to_tsvector('public.arquivio', search_text)) "
            "FROM document_chunks"))
        assert "acao" in connection.scalar(text(
            "SELECT search_vector_v2::text FROM document_chunks WHERE search_text = 'ação 1'"))


def test_backfill_rejects_invalid_arguments(engine):  # noqa: F811
    with pytest.raises(ValueError):
        backfill(engine, batch=0)
