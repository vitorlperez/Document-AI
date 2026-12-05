"""Busca sem acento, fase expand (ADR-0025): ``unaccent``, config ``public.arquivio`` e ``search_vector_v2``.

PostgreSQL only. A coluna nasce nula e sem default (só metadado, sem reescrever a tabela); o trigger a mantém para
linhas novas e o ``scripts/backfill_search_vector_v2.py`` cobre as antigas. ``search_vector`` e seu índice ficam: o
contract (drop) é uma migração futura, depois de 7 dias de observação. ``CONCURRENTLY`` exige ficar fora da transação.

Reexecutável: tudo antes do ``autocommit_block`` é idempotente, porque se o ``CREATE INDEX CONCURRENTLY`` falhar esses passos
já foram commitados e a versão segue em 0043.
"""

from alembic import op

revision = "20261205_0044"
down_revision = "20261024_0043"
branch_labels = None
depends_on = None

_TRIGGER_FUNCTION = "public.arquivio_search_vector_v2_trigger"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("CREATE EXTENSION IF NOT EXISTS unaccent")
    op.execute(
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_ts_config "
        "WHERE cfgname = 'arquivio' AND cfgnamespace = 'public'::regnamespace) THEN "
        "CREATE TEXT SEARCH CONFIGURATION public.arquivio (COPY = pg_catalog.simple); END IF; END $$"
    )
    op.execute(
        "ALTER TEXT SEARCH CONFIGURATION public.arquivio "
        "ALTER MAPPING FOR asciiword, word, numword, asciihword, hword, numhword, "
        "hword_asciipart, hword_part, hword_numpart "
        "WITH public.unaccent, pg_catalog.simple"
    )
    op.execute("ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS search_vector_v2 tsvector")
    op.execute(
        f"CREATE OR REPLACE FUNCTION {_TRIGGER_FUNCTION}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN NEW.search_vector_v2 := to_tsvector('public.arquivio'::regconfig, NEW.search_text); "
        "RETURN NEW; END $$"
    )
    op.execute("DROP TRIGGER IF EXISTS document_chunks_search_vector_v2 ON document_chunks")
    op.execute(
        "CREATE TRIGGER document_chunks_search_vector_v2 BEFORE INSERT OR UPDATE OF search_text "
        f"ON document_chunks FOR EACH ROW EXECUTE FUNCTION {_TRIGGER_FUNCTION}()"
    )
    with op.get_context().autocommit_block():
        op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_document_chunks_search_vector_v2 "
                   "ON document_chunks USING gin (search_vector_v2)")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_document_chunks_search_vector_v2")
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP TRIGGER IF EXISTS document_chunks_search_vector_v2 ON document_chunks")
    op.execute(f"DROP FUNCTION IF EXISTS {_TRIGGER_FUNCTION}()")
    op.execute("ALTER TABLE document_chunks DROP COLUMN IF EXISTS search_vector_v2")
    op.execute("DROP TEXT SEARCH CONFIGURATION IF EXISTS public.arquivio")
    op.execute("DROP EXTENSION IF EXISTS unaccent")
