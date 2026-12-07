"""Hybrid search (ADR-0025): lexical (accent-insensitive) + semantic fused by RRF, falling back to lexical alone.

A document is its best chunk (max RRF, never the sum). Without an embedder, quota, key or an answer within
``EMBED_TIMEOUT_SECONDS`` the result is exactly the lexical search. Fallback logs never carry the query text.
"""

import logging
import math
import time
import weakref
from typing import Protocol
from uuid import UUID

from sqlalchemy import Engine, create_engine, literal, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.audit_usage.service import UsageLimitExceeded, UsageService
from app.core.scoping import OrganizationScope
from app.core.sqlids import ids_clause
from app.core.vector import EMBEDDING_DIMENSIONS
from app.integrations.models import DataSource
from app.knowledge.models import Document, DocumentChunk
from app.knowledge.openai_provider import AIProviderUnavailable, request_deadline
from app.knowledge.questions import EMBEDDING_MODEL, query_terms
from app.knowledge.retrieval import (
    MAX_SEARCH_LIMIT,
    ChunkRow,
    RetrievalService,
    SearchFilters,
    SearchHit,
    candidate_depth,
)
from app.knowledge.similarity import SimilarityIndex, default_similarity
from app.library.service import LibraryService, QuestionSelection
from app.spaces.access import SpaceAccessResolver
from app.workspaces.models import WorkspaceFolder

logger = logging.getLogger("document_intelligence.search")

RRF_K = 60
MIN_CANDIDATE_DEPTH = 50  # chunks per side: max(50, lexical depth)
EMBED_TIMEOUT_SECONDS = 2.0  # total budget of the semantic side: quota charge + embedding
METER_POOL_TIMEOUT_SECONDS = 0.3  # waiting for a connection of the meter's own small pool
METER_LOCK_TIMEOUT_MS = 400  # the quota row is shared with chat and sync, which hold it for a whole request
QUERY_EMBED_CHARS = 500
# Floor of the semantic candidate (cosine, text-embedding-3-small). Calibrated on the golden set's real embeddings:
# every `semantic` case scores >= 0.327 against its target and every `negative` query stays <= 0.289 against the
# whole corpus, so 0.31 sits between them. A true topical neighbour (a food query vs a restaurant menu: 0.505)
# cannot be separated by any floor; that is what the lexical side and the ranking are for.
VECTOR_MIN_SIMILARITY = 0.31

_FALLBACK_ERRORS = (
    AIProviderUnavailable, UsageLimitExceeded, ValueError, KeyError, TypeError, IndexError, SQLAlchemyError,
)  # SQLAlchemyError: lock timeout, pool timeout or database failure on the quota row or the vector query


class QueryEmbedder(Protocol):
    def embed(self, *, texts: list[str]) -> list[list[float]]: ...


class UsageMeter(Protocol):
    def charge(self, *, scope: OrganizationScope, tokens: int) -> None:
        """Raises ``UsageLimitExceeded`` when the quota is spent or the organization is read-only."""
        ...


_METER_ENGINES: "weakref.WeakKeyDictionary[Engine, Engine]" = weakref.WeakKeyDictionary()


def _meter_bind(bind):
    """PostgreSQL: a small engine of the meter's own, so the quota charge never competes for the main pool.

    A search already holds one main-pool connection while it charges; N concurrent searches on a pool of N would
    otherwise wait ``pool_timeout`` (30 s) for a second one. Created once per main engine, same URL, no overflow,
    short waits. Other dialects (SQLite tests) keep the given bind, since a second engine would be another database.
    """
    if bind.dialect.name != "postgresql" or not isinstance(bind, Engine):
        return bind
    engine = _METER_ENGINES.get(bind)
    if engine is None:
        engine = _METER_ENGINES[bind] = create_engine(
            bind.url, pool_size=2, max_overflow=0, pool_timeout=METER_POOL_TIMEOUT_SECONDS, pool_pre_ping=True,
            connect_args={"connect_timeout": 1},
        )
    return engine


class TransactionalUsageMeter:
    """Charges ``embedding_tokens`` in its own committed transaction (the MCP session never commits)."""

    def __init__(self, session: Session):
        self.bind = _meter_bind(session.get_bind())

    def charge(self, *, scope: OrganizationScope, tokens: int) -> None:
        with Session(bind=self.bind) as own:
            if own.get_bind().dialect.name == "postgresql":  # SET LOCAL: never wait long on a row chat/sync is holding
                own.execute(text("SELECT set_config('lock_timeout', :value, true)"), {"value": f"{METER_LOCK_TIMEOUT_MS}ms"})
            UsageService(own).check_and_record(scope=scope, metric="embedding_tokens", increment=tokens)
            own.commit()


class HybridRetriever:
    def __init__(
        self, session: Session, embedder: QueryEmbedder | None, *, similarity: SimilarityIndex | None = None,
        meter: UsageMeter | None = None,
    ):
        self.session = session
        self.embedder = embedder
        self.similarity = similarity
        self.meter = meter or TransactionalUsageMeter(session)
        self._lexical = RetrievalService(session)

    def search(
        self, *, scope: OrganizationScope, user_id: UUID, query: str, selection: QuestionSelection | None,
        limit: int = 10, filters: SearchFilters | None = None,
    ) -> list[SearchHit]:
        LibraryService(self.session).require_member(scope=scope, user_id=user_id)
        access = SpaceAccessResolver(self.session).resolve(scope=scope, user_id=user_id)
        terms = sorted(query_terms(query))
        if not terms or selection is None or not selection.all_folder_ids:
            return []
        limit = max(1, min(limit, MAX_SEARCH_LIMIT))
        depth = max(MIN_CANDIDATE_DEPTH, candidate_depth(limit))
        lexical = self._lexical._lexical_chunks(scope, selection, access, terms, depth=depth, filters=filters)
        semantic = self._semantic_chunks(scope, selection, access, query, depth=depth, filters=filters)
        rows = lexical if not semantic else self._fuse(lexical, semantic)
        return self._lexical._to_hits(rows, terms, access, limit=limit)

    def _semantic_chunks(self, scope, selection, access, query: str, *, depth: int, filters=None) -> list[ChunkRow]:
        """Best chunks by meaning as rows (best first); ``[]`` on any fallback reason."""
        if self.embedder is None:
            return []
        deadline = time.monotonic() + EMBED_TIMEOUT_SECONDS  # one budget for the charge and the embedding
        try:
            self.meter.charge(scope=scope, tokens=max(1, (len(query[:QUERY_EMBED_CHARS]) + 3) // 4))
            with request_deadline(deadline):
                vector = self.embedder.embed(texts=[query[:QUERY_EMBED_CHARS]])[0]
            self._validate(vector)
            with self.session.begin_nested():  # a database error here must not poison the session the lexical side uses
                return self._vector_rows(scope, selection, access, vector, depth=depth, filters=filters)
        except _FALLBACK_ERRORS as error:
            logger.warning("search_hybrid_fallback reason=%s", type(error).__name__)  # never the query text
            return []

    def _validate(self, vector: list[float]) -> None:
        if not vector or any(not isinstance(item, int | float) or not math.isfinite(item) for item in vector):
            raise ValueError("invalid embedding")
        if self.session.get_bind().dialect.name == "postgresql" and len(vector) != EMBEDDING_DIMENSIONS:
            raise ValueError("unexpected embedding dimensions")

    def _vector_rows(self, scope, selection, access, vector: list[float], *, depth: int, filters=None) -> list[ChunkRow]:
        filters = [*self._lexical._scoped(scope, selection, access, filters), DocumentChunk.embedding_model == EMBEDDING_MODEL]
        similarity = self.similarity or default_similarity(self.session)
        scores = similarity.top(self.session, filters=filters, question_embedding=vector, limit=depth)
        ranked = {chunk_id: score for chunk_id, score in scores.items() if score >= VECTOR_MIN_SIMILARITY}
        if not ranked:
            return []
        # Reload under the same scope again (defense in depth): ids from the index are never trusted alone.
        by_id = {row[1].id: row for row in self.session.execute(
            select(Document, DocumentChunk, literal(0.0).label("score"), DataSource.provider, WorkspaceFolder.source_id)
            .join(DocumentChunk, DocumentChunk.document_id == Document.id)
            .join(WorkspaceFolder, WorkspaceFolder.id == Document.workspace_folder_id)
            .join(DataSource, DataSource.id == WorkspaceFolder.source_id)
            .where(*filters, ids_clause(self.session, DocumentChunk.id, list(ranked)),
                   DataSource.organization_id == scope.organization_id)
        ).all()}
        return [by_id[chunk_id] for chunk_id in ranked if chunk_id in by_id]

    @staticmethod
    def _fuse(lexical: list[ChunkRow], semantic: list[ChunkRow]) -> list[tuple]:
        """RRF per chunk, ``sum(1 / (RRF_K + rank))`` over the sides where it appears; ties by name, id, position."""
        fused: dict[UUID, float] = {}
        rows: dict[UUID, ChunkRow] = {}
        for side in (lexical, semantic):
            for rank, row in enumerate(side, start=1):
                chunk_id = row[1].id
                rows.setdefault(chunk_id, row)
                fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
        ordered = sorted(
            rows.values(), key=lambda row: (-fused[row[1].id], row[0].name, str(row[0].id), row[1].position),
        )
        return [(row[0], row[1], fused[row[1].id], row[3], row[4]) for row in ordered]
