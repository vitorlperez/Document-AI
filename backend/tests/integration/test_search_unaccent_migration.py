"""Migração 0044 (expand): a config ``arquivio`` tira o acento nos dois lados e o downgrade limpa tudo."""
import pytest
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from app.knowledge.models import DocumentChunk
from app.knowledge.questions import EMBEDDING_MODEL
from tests.access_helpers import seed_tenant
from tests.integration.test_pgvector_search import engine, run_alembic  # noqa: F401

pytestmark = pytest.mark.postgres


def test_trigger_fills_v2_without_accents_and_search_vector_keeps_them(engine):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    tenant = seed_tenant(factory, "Mig", "Relatório de AÇÃO")
    with engine.connect() as connection:
        v2, old = connection.execute(text(
            "SELECT search_vector_v2::text, search_vector::text FROM document_chunks")).one()
        assert v2 == "'acao':3 'de':2 'relatorio':1"
        assert "relatório" in old  # a coluna antiga segue como estava
        assert connection.scalar(text(
            "SELECT search_vector_v2 @@ to_tsquery('public.arquivio', 'relatório | acao') FROM document_chunks"))
    with factory.begin() as session:  # UPDATE OF search_text refaz o vetor; um UPDATE de outra coluna não
        chunk = session.query(DocumentChunk).filter_by(organization_id=tenant.organization_id).one()
        chunk.search_text = "são paulo"
        chunk.embedding_model = EMBEDDING_MODEL
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT search_vector_v2::text FROM document_chunks")) == "'paulo':2 'sao':1"
        assert connection.scalar(text("SELECT indisvalid FROM pg_index "
                                      "WHERE indexrelid = 'ix_document_chunks_search_vector_v2'::regclass"))


def test_downgrade_removes_every_object(engine, test_database_url):  # noqa: F811
    run_alembic("downgrade", "20261024_0043", database_url=test_database_url)
    with engine.connect() as connection:
        assert connection.scalar(text(
            "SELECT count(*) FROM information_schema.columns WHERE table_name = 'document_chunks' "
            "AND column_name = 'search_vector_v2'")) == 0
        assert connection.scalar(text("SELECT count(*) FROM pg_ts_config WHERE cfgname = 'arquivio'")) == 0
        assert connection.scalar(text("SELECT count(*) FROM pg_extension WHERE extname = 'unaccent'")) == 0
        assert connection.scalar(text("SELECT count(*) FROM pg_proc WHERE proname = 'arquivio_search_vector_v2_trigger'")) == 0
        assert connection.scalar(text("SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_document_chunks_search_vector_v2'")) == 0
    run_alembic("upgrade", "head", database_url=test_database_url)  # o fixture ainda faz downgrade base


@pytest.mark.parametrize("index_state", ["valid", "missing", "invalid"])
def test_0044_is_rerunnable_after_a_failed_concurrent_index(engine, test_database_url, index_state):  # noqa: F811
    """Falha do CREATE INDEX CONCURRENTLY deixa tudo antes do bloco gravado e a versão em 0043: reexecutar tem de passar."""
    index = "ix_document_chunks_search_vector_v2"
    with engine.begin() as connection:
        if index_state == "missing":
            connection.execute(text(f"DROP INDEX {index}"))
        elif index_state == "invalid":
            connection.execute(text(f"UPDATE pg_index SET indisvalid = false WHERE indexrelid = '{index}'::regclass"))
    run_alembic("stamp", "20261024_0043", database_url=test_database_url)
    if index_state == "invalid":  # o runbook manda dropar o índice INVALID e repetir o deploy
        with engine.begin() as connection:
            connection.execute(text(f"DROP INDEX {index}"))
    run_alembic("upgrade", "head", database_url=test_database_url)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT indisvalid FROM pg_index "
                                      f"WHERE indexrelid = '{index}'::regclass"))
        assert connection.scalar(text("SELECT count(*) FROM pg_ts_config WHERE cfgname = 'arquivio'")) == 1
        assert connection.scalar(text("SELECT count(*) FROM pg_trigger "
                                      "WHERE tgname = 'document_chunks_search_vector_v2'")) == 1
