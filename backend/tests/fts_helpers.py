"""DDL de busca textual para fixtures que montam o esquema com ``create_all`` (a migração não roda nelas)."""

from sqlalchemy import text
from sqlalchemy.engine import Connection

_STATEMENTS = (
    "CREATE EXTENSION IF NOT EXISTS unaccent",
    "DROP TEXT SEARCH CONFIGURATION IF EXISTS public.arquivio",  # config não tem IF NOT EXISTS
    "CREATE TEXT SEARCH CONFIGURATION public.arquivio (COPY = pg_catalog.simple)",
    (
        "ALTER TEXT SEARCH CONFIGURATION public.arquivio ALTER MAPPING FOR asciiword, word, numword, asciihword, "
        "hword, numhword, hword_asciipart, hword_part, hword_numpart WITH public.unaccent, pg_catalog.simple"
    ),
    (
        "ALTER TABLE document_chunks ADD COLUMN search_vector tsvector "
        "GENERATED ALWAYS AS (to_tsvector('simple', coalesce(search_text, ''))) STORED"
    ),
    "ALTER TABLE document_chunks ADD COLUMN search_vector_v2 tsvector",
)


def install_fts_schema(connection: Connection) -> None:
    """Colunas ``search_vector`` e ``search_vector_v2`` (nula: a leitura cai no fallback) e a config ``arquivio``."""
    for statement in _STATEMENTS:
        connection.execute(text(statement))


def uninstall_fts_schema(connection: Connection) -> None:
    """Desfaz o que ``install_fts_schema`` deixa fora do ``drop_all`` (a config sobreviveria e quebraria a 0044)."""
    connection.execute(text("DROP TEXT SEARCH CONFIGURATION IF EXISTS public.arquivio"))
