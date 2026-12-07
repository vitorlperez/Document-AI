"""Read-only MCP tools. Scope comes only from the Principal; arguments carry no tenant/URL selectors."""

import base64
import binascii
import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.access.principal import Principal
from app.access.scope import ScopedAccess
from app.ingestion.service import SyncAccessDenied
from app.knowledge.hybrid import HybridRetriever, QueryEmbedder
from app.knowledge.models import Document
from app.knowledge.retrieval import (
    LIST_DOCUMENTS_PAGE,
    MAX_SEARCH_LIMIT,
    InvalidOffset,
    RetrievalService,
    SearchFilters,
)
from app.knowledge.untrusted import UNTRUSTED_NOTICE, strip_invisible
from app.library.service import LibraryService
from app.spaces.service import SpaceNotFound

MCP_TOOL_NAMES = ("search", "fetch", "list_sources", "list_documents")
TITLE_CHARS = 300
SEARCH_LIMIT = 10
# Every page re-runs the same ranked window (limit fixed at the hybrid cap) and slices it, so the order is stable between
# pages. Cost: hybrid derives candidate depth max(50, 5 x limit) = 100 chunks per side, deeper than a limit-10 search (50).
SEARCH_WINDOW = MAX_SEARCH_LIMIT
MAX_PAGE_LIMIT = MAX_SEARCH_LIMIT
MAX_PROVIDER_CHARS = 64


class ToolNotFound(Exception):
    """Foreign, out-of-scope, malformed and nonexistent ids are indistinguishable."""


def _selection(session: Session, principal: Principal):
    try:
        return ScopedAccess(session, principal).selection(None)
    except SyncAccessDenied:
        return None


def _space_ids(raw: list[str] | None) -> list[UUID] | None:
    try:
        return [UUID(item) for item in raw] if raw else None
    except (ValueError, AttributeError, TypeError) as error:
        raise ToolNotFound from error


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:16]


def _encode_cursor(position: object, digest: str) -> str:
    raw = json.dumps({"p": position, "h": digest}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str | None, digest: str):
    """Opaque cursor = position + hash of the request it belongs to. Scope is never read from it (re-applied server side)."""
    if cursor is None:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(data, dict) or data.get("h") != digest:
            raise ToolNotFound
        return data["p"]
    except (ValueError, TypeError, KeyError, binascii.Error) as error:
        raise ToolNotFound from error


def _limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PAGE_LIMIT:
        raise ToolNotFound
    return value


def _modified_after(raw: object) -> datetime | None:
    if raw is None:
        return None
    try:
        value = datetime.fromisoformat(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError) as error:
        raise ToolNotFound from error
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _provider(raw: object) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw or len(raw) > MAX_PROVIDER_CHARS:
        raise ToolNotFound
    return raw


def _spaces(refs) -> list[dict[str, str]]:
    return [{"id": str(ref.id), "name": strip_invisible(ref.name)[:TITLE_CHARS]} for ref in refs]


def run_search(
    session: Session, principal: Principal, query: str, space_ids: list[str] | None = None, *,
    limit: int = SEARCH_LIMIT, cursor: str | None = None, provider: str | None = None,
    modified_after: str | None = None, embedder: QueryEmbedder | None = None,
) -> dict[str, object]:
    principal.require("search:read")
    limit, provider, after = _limit(limit), _provider(provider), _modified_after(modified_after)
    spaces = _space_ids(space_ids)
    digest = _digest(
        query[:500], provider or "", after.isoformat() if after else "",
        ",".join(sorted(str(item) for item in spaces or [])),
    )
    start = _decode_cursor(cursor, digest) or 0
    if isinstance(start, bool) or not isinstance(start, int) or not 0 <= start < SEARCH_WINDOW:
        raise ToolNotFound
    access = ScopedAccess(session, principal)
    try:
        with access.narrowed(spaces):  # a Space that is not the user's does not exist
            hits = HybridRetriever(session, embedder).search(
                scope=principal.scope, user_id=principal.user_id, query=query[:500],
                selection=_selection(session, principal), limit=SEARCH_WINDOW,
                filters=SearchFilters(provider=provider, modified_after=after),
            )
    except SpaceNotFound as error:
        raise ToolNotFound from error
    page = hits[start : start + limit]
    more = start + limit < len(hits)
    return {"results": [
        {"id": str(hit.document_id), "title": strip_invisible(hit.title)[:TITLE_CHARS], "url": hit.url,
         "text": strip_invisible(hit.snippet), "spaces": _spaces(hit.spaces)}
        for hit in page
    ], "next_cursor": _encode_cursor(start + limit, digest) if more else None,
        "metadata": {"content_trust": "untrusted_document_content", "notice": UNTRUSTED_NOTICE}}


def run_fetch(session: Session, principal: Principal, id: str, offset: int = 0) -> dict[str, object]:
    principal.require("documents:read")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ToolNotFound
    try:
        document_id = UUID(id)
    except (ValueError, AttributeError, TypeError) as error:
        raise ToolNotFound from error
    try:
        fetched = RetrievalService(session).fetch(
            scope=principal.scope, user_id=principal.user_id, document_id=document_id,
            selection=_selection(session, principal), offset=offset,
        )
    except InvalidOffset as error:  # raised only for a document in scope: same generic error as a missing one
        raise ToolNotFound from error
    if fetched is None:
        raise ToolNotFound
    return {
        "id": str(fetched.document_id), "title": strip_invisible(fetched.title)[:TITLE_CHARS], "text": fetched.text,
        "url": fetched.url, "offset": fetched.offset, "total_chars": fetched.total_chars,
        "next_offset": fetched.next_offset, "content_version": fetched.content_version,
        "metadata": {
            "content_trust": "untrusted_document_content", "notice": UNTRUSTED_NOTICE,
            "source_provider": fetched.source_provider, "mime_type": fetched.mime_type,
            "modified_at": fetched.modified_at.isoformat() if fetched.modified_at else None,
            "truncated": fetched.truncated,
        },
    }


def run_list_sources(session: Session, principal: Principal) -> dict[str, object]:
    principal.require("search:read")
    contexts = LibraryService(session).question_contexts(scope=principal.scope, user_id=principal.user_id)
    if principal.node_ids:
        selection = _selection(session, principal)
        folders = set(session.scalars(select(Document.workspace_folder_id).where(
            Document.organization_id == principal.organization_id,
            Document.id.in_(selection.document_ids or []),
        ))) if selection else set()
        contexts = [context for context in contexts if context.id in folders]
    return {"sources": [
        {"id": str(c.id), "name": strip_invisible(c.name)[:TITLE_CHARS], "provider": c.source_provider,
         "status": c.query_status, "spaces": _spaces(c.spaces)}
        for c in contexts
    ]}


def run_list_documents(
    session: Session, principal: Principal, source_id: str, cursor: str | None = None,
) -> dict[str, object]:
    principal.require("search:read")
    try:
        folder_id = UUID(source_id)
    except (ValueError, AttributeError, TypeError) as error:
        raise ToolNotFound from error
    digest = _digest(str(folder_id))
    position = _decode_cursor(cursor, digest)
    after = None
    if position is not None:
        try:
            name, last_id = position
            after = (str(name), UUID(str(last_id)))
        except (ValueError, TypeError) as error:
            raise ToolNotFound from error
    listed = RetrievalService(session).list_documents(
        scope=principal.scope, user_id=principal.user_id, selection=_selection(session, principal),
        folder_id=folder_id, after=after, limit=LIST_DOCUMENTS_PAGE,
    )
    if listed is None:
        raise ToolNotFound
    items, more = listed
    return {"documents": [
        {"id": str(item.document_id), "title": strip_invisible(item.title)[:TITLE_CHARS], "url": item.url,
         "mime_type": item.mime_type, "provider": item.provider,
         "modified_at": item.modified_at.isoformat() if item.modified_at else None}
        for item in items
    ], "next_cursor": _encode_cursor([items[-1].title, str(items[-1].document_id)], digest) if more else None,
        "metadata": {"content_trust": "untrusted_document_content", "notice": UNTRUSTED_NOTICE}}
