"""Evidence retrieval without generation, always tenant/member scoped (search and fetch tools)."""

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from sqlalchemy import Row, and_, case, func, literal_column, or_, select
from sqlalchemy.orm import Session

from app.core.scoping import OrganizationScope
from app.core.sqlids import ids_clause
from app.integrations.models import DataSource
from app.knowledge.models import Document, DocumentChunk
from app.knowledge.questions import join_overlapping_text, query_terms
from app.knowledge.space_seals import spaces_by_document
from app.knowledge.untrusted import strip_invisible
from app.library.service import LibraryService, QuestionSelection
from app.spaces.access import SpaceAccess, SpaceAccessResolver, SpaceRef
from app.spaces.readable import readable_document_clause
from app.workspaces.models import WorkspaceFolder

MAX_FETCH_CHARS = 100_000  # Claude tolerates ~150k characters per tool result
MAX_SEARCH_LIMIT = 20
LIST_DOCUMENTS_PAGE = 50
SNIPPET_CHARS = 400
CANDIDATES_PER_RESULT = 5  # lexical chunks fetched per requested hit; hybrid.py derives its depth from this

# One ranked chunk row: (Document, DocumentChunk, score, DataSource.provider, WorkspaceFolder.source_id)
ChunkRow = Row[tuple[Document, DocumentChunk, float, str | None, UUID]]


def _tail_join(left: str, right: str) -> str:
    """``join_overlapping_text(left, right)`` in time proportional to ``right``, not to ``left``.

    The join only reads the whole ``left`` for the two substring checks (C-speed ``in``) and, for the overlap, its last
    ``len(right words)`` tokens. So the overlap runs on a tail of ``left`` that starts at a word boundary and holds at
    least that many whole words (grown until it does), and the untouched head is glued back. Same result as the
    reference join; the tests compare both on a 300k document.
    """
    if right in left:
        return left
    if left in right:
        return right
    need = len(re.findall(r"\S+", right)) + 1
    size = 2 * len(right) + 64
    while size < len(left):
        tail = left[-size:]
        match = re.search(r"\s", tail)
        if match is not None:
            tail_start = len(left) - size + match.end()
            tail = left[tail_start:]
            if len(re.findall(r"\S+", tail)) >= need:
                joined = join_overlapping_text(tail, right)
                if joined.startswith(tail.rstrip()):  # defensive: the join only ever extends or trims trailing blanks
                    return left[:tail_start] + joined
                break
        size *= 2
    return join_overlapping_text(left, right)


def candidate_depth(limit: int) -> int:
    return limit * CANDIDATES_PER_RESULT


def _fold(text: str) -> str:
    """Lowercase without accents, one output character per input character (positions map back to the original)."""
    return "".join(unicodedata.normalize("NFD", char.lower())[0] for char in text)


def _snippet(text: str, terms: list[str], *, limit: int) -> str:
    """Excerpt around the first matching term, accent-insensitive like the index (ADR-0025)."""
    folded = _fold(text)
    position = next((found for term in terms if (found := folded.find(_fold(term))) >= 0), -1)
    start = max(0, position - 80)
    excerpt = text[start : start + limit].strip()
    return f"…{excerpt}" if start else excerpt


@dataclass(frozen=True)
class SearchHit:
    document_id: UUID
    title: str
    url: str
    snippet: str
    page_number: int | None
    score: float
    source_provider: str | None
    spaces: tuple[SpaceRef, ...] = ()  # the caller's Spaces that grant this file (all copies merged)


@dataclass(frozen=True)
class FetchedDocument:
    document_id: UUID
    title: str
    url: str
    text: str
    source_provider: str | None
    mime_type: str
    modified_at: datetime | None
    truncated: bool
    offset: int = 0
    total_chars: int = 0
    next_offset: int | None = None
    content_version: str = ""  # Document.content_hash: lets a reader notice a change between pages


class InvalidOffset(ValueError):
    """Offset outside the assembled text (raised only after the document was found in scope)."""


@dataclass(frozen=True)
class SearchFilters:
    provider: str | None = None  # DataSource.provider of the folder's source
    modified_after: datetime | None = None  # Document.modified_at >= value; NULL modified_at never matches


@dataclass(frozen=True)
class DocumentListing:
    document_id: UUID
    title: str
    url: str
    mime_type: str
    modified_at: datetime | None
    provider: str | None


class RetrievalService:
    def __init__(self, session: Session):
        self.session = session

    def _scoped(
        self, scope: OrganizationScope, selection: QuestionSelection, access: SpaceAccess,
        search_filters: SearchFilters | None = None,
    ):
        filters = [
            Document.organization_id == scope.organization_id,
            ids_clause(self.session, Document.workspace_folder_id, selection.all_folder_ids),
            readable_document_clause(self.session, access),  # whole scopes AND files below granted folders
            Document.index_status == "indexed",
            DocumentChunk.organization_id == scope.organization_id,
            ids_clause(self.session, DocumentChunk.workspace_folder_id, selection.all_folder_ids),
            DocumentChunk.workspace_folder_id == Document.workspace_folder_id,
        ]
        if selection.document_ids is not None:
            filters.append(ids_clause(self.session, Document.id, selection.document_ids))
        if search_filters is not None:
            if search_filters.provider is not None:
                filters.append(Document.workspace_folder_id.in_(
                    select(WorkspaceFolder.id).join(DataSource, DataSource.id == WorkspaceFolder.source_id).where(
                        DataSource.organization_id == scope.organization_id,
                        WorkspaceFolder.organization_id == scope.organization_id,
                        DataSource.provider == search_filters.provider,
                    )
                ))
            if search_filters.modified_after is not None:
                filters.append(Document.modified_at >= search_filters.modified_after)
        return filters

    def search(
        self, *, scope: OrganizationScope, user_id: UUID, query: str, selection: QuestionSelection | None,
        limit: int = 10, filters: SearchFilters | None = None,
    ) -> list[SearchHit]:
        LibraryService(self.session).require_member(scope=scope, user_id=user_id)
        access = SpaceAccessResolver(self.session).resolve(scope=scope, user_id=user_id)
        terms = sorted(query_terms(query))  # alphanumeric tokens only: safe to join into a tsquery
        if not terms or selection is None or not selection.all_folder_ids:
            return []
        limit = max(1, min(limit, MAX_SEARCH_LIMIT))
        rows = self._lexical_chunks(scope, selection, access, terms, depth=candidate_depth(limit), filters=filters)
        return self._to_hits(rows, terms, access, limit=limit)

    def _lexical_chunks(
        self, scope: OrganizationScope, selection: QuestionSelection, access: SpaceAccess, terms: list[str], *,
        depth: int, filters: SearchFilters | None = None,
    ) -> list[ChunkRow]:
        """Top ``depth`` chunks as ``(Document, DocumentChunk, rank, provider, source_id)``: rank desc, name, id, position."""
        filters = self._scoped(scope, selection, access, filters)
        if self.session.bind is not None and self.session.bind.dialect.name == "postgresql":
            # v2 (config arquivio: unaccent + simple) with fallback to the old column while v2 is NULL (ADR-0025)
            joined = " | ".join(terms)
            query_v2, query_old = func.to_tsquery("public.arquivio", joined), func.to_tsquery("simple", joined)
            vector_v2 = literal_column("document_chunks.search_vector_v2")
            vector_old = literal_column("document_chunks.search_vector")
            rank = case(
                (vector_v2.is_(None), func.ts_rank_cd(vector_old, query_old)),
                else_=func.ts_rank_cd(vector_v2, query_v2),
            )
            filters.append(or_(
                vector_v2.op("@@")(query_v2),
                and_(vector_v2.is_(None), vector_old.op("@@")(query_old)),
            ))
        else:  # SQLite test path, same as search.py:74-80
            rank = func.length(DocumentChunk.text) * 0 + 1.0
            filters.append(or_(*(func.lower(DocumentChunk.search_text).contains(t) for t in terms)))
        return list(self.session.execute(
            select(Document, DocumentChunk, rank.label("score"), DataSource.provider, WorkspaceFolder.source_id)
            .join(DocumentChunk, DocumentChunk.document_id == Document.id)
            .join(WorkspaceFolder, WorkspaceFolder.id == Document.workspace_folder_id)
            .join(DataSource, DataSource.id == WorkspaceFolder.source_id)
            .where(*filters, DataSource.organization_id == scope.organization_id)
            .order_by(rank.desc(), Document.name, Document.id, DocumentChunk.position)
            .limit(depth)
        ).all())

    def _to_hits(self, rows: Sequence[ChunkRow], terms: list[str], access: SpaceAccess, *, limit: int) -> list[SearchHit]:
        """Collapse ranked chunk rows into at most ``limit`` hits (best chunk per file), with Space seals and snippet."""
        # One logical file = (source, external id): copies in several folders collapse into the best-ranked hit.
        best: dict[tuple[UUID, str], SearchHit] = {}
        for document, chunk, score, provider, source_id in rows:
            key = (source_id, document.external_file_id)
            if key in best:
                continue
            best[key] = SearchHit(
                document_id=document.id, title=document.name, url=document.source_url,
                snippet=strip_invisible(_snippet(chunk.text, terms, limit=SNIPPET_CHARS)),
                page_number=chunk.page_number, score=float(score), source_provider=provider,
            )
        hits = list(best.values())[:limit]
        sealed = spaces_by_document(self.session, access, [hit.document_id for hit in hits])
        return [replace(hit, spaces=sealed.get(hit.document_id, ())) for hit in hits]

    def fetch(
        self, *, scope: OrganizationScope, user_id: UUID, document_id: UUID,
        selection: QuestionSelection | None, max_chars: int = MAX_FETCH_CHARS, offset: int = 0,
    ) -> FetchedDocument | None:
        LibraryService(self.session).require_member(scope=scope, user_id=user_id)
        if selection is None or (selection.document_ids is not None and document_id not in selection.document_ids):
            return None
        access = SpaceAccessResolver(self.session).resolve(scope=scope, user_id=user_id)
        row = self.session.execute(
            select(Document, DataSource.provider)
            .join(WorkspaceFolder, WorkspaceFolder.id == Document.workspace_folder_id)
            .join(DataSource, DataSource.id == WorkspaceFolder.source_id)
            .where(
                Document.id == document_id, Document.organization_id == scope.organization_id,
                ids_clause(self.session, Document.workspace_folder_id, selection.all_folder_ids),
                readable_document_clause(self.session, access), Document.index_status == "indexed",
                DataSource.organization_id == scope.organization_id,
            )
        ).first()
        if row is None:
            return None
        document, provider = row
        text = ""
        for chunk_text in self.session.scalars(
            select(DocumentChunk.text)
            .where(DocumentChunk.document_id == document.id, DocumentChunk.organization_id == scope.organization_id)
            .order_by(DocumentChunk.position)
        ):
            text = _tail_join(text, chunk_text) if text else chunk_text
        clean = strip_invisible(text)
        if offset < 0 or offset > len(clean):
            raise InvalidOffset
        end = offset + max_chars
        return FetchedDocument(
            document_id=document.id, title=document.name, url=document.source_url, text=clean[offset:end],
            source_provider=provider, mime_type=document.mime_type, modified_at=document.modified_at,
            truncated=len(clean) > end, offset=offset, total_chars=len(clean),
            next_offset=end if len(clean) > end else None, content_version=document.content_hash,
        )

    def list_documents(
        self, *, scope: OrganizationScope, user_id: UUID, selection: QuestionSelection | None, folder_id: UUID,
        after: tuple[str, UUID] | None = None, limit: int = LIST_DOCUMENTS_PAGE,
    ) -> tuple[list[DocumentListing], bool] | None:
        """One page of indexed, readable documents of a folder by (name, id); ``None`` when the folder is not in scope."""
        LibraryService(self.session).require_member(scope=scope, user_id=user_id)
        if selection is None or folder_id not in selection.all_folder_ids:
            return None
        access = SpaceAccessResolver(self.session).resolve(scope=scope, user_id=user_id)
        filters = [
            Document.organization_id == scope.organization_id,
            Document.workspace_folder_id == folder_id,
            readable_document_clause(self.session, access),
            Document.index_status == "indexed",
            DataSource.organization_id == scope.organization_id,
        ]
        if selection.document_ids is not None:
            filters.append(ids_clause(self.session, Document.id, selection.document_ids))
        if after is not None:
            name, last_id = after
            filters.append(or_(Document.name > name, and_(Document.name == name, Document.id > last_id)))
        rows = self.session.execute(
            select(Document, DataSource.provider)
            .join(WorkspaceFolder, WorkspaceFolder.id == Document.workspace_folder_id)
            .join(DataSource, DataSource.id == WorkspaceFolder.source_id)
            .where(*filters).order_by(Document.name, Document.id).limit(limit + 1)
        ).all()
        listings = [
            DocumentListing(
                document_id=document.id, title=document.name, url=document.source_url, mime_type=document.mime_type,
                modified_at=document.modified_at, provider=provider,
            )
            for document, provider in rows[:limit]
        ]
        if not listings and after is None and selection.document_ids is not None:
            return None  # a key restricted to nodes sees only folders that hold one of them (as list_sources)
        return listings, len(rows) > limit
