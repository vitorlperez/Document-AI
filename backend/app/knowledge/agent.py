"""The document agent: one framework-independent flow over bounded local tools.

classify intent (small model, closed schema) -> execute tools -> synthesize one
grounded answer -> attach citations. The library is a local projected catalog,
not a live provider inventory. Listing always means direct children from that
catalog; search and retrieval never access remote URLs, credentials, or arbitrary
database records.
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import ClassVar, Protocol, runtime_checkable
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.logging import log_agent_phase
from app.core.scoping import OrganizationScope
from app.knowledge.conversation_memory import (
    MAX_HISTORY_MESSAGES,  # noqa: F401 -- compatibility re-export
    MAX_PLANNER_HISTORY_MESSAGES,
    ConversationService,  # noqa: F401 -- compatibility re-export
    ConversationState,
    _answer_provenance,
    _latest_answer_index,
    _previous_cited_files,
    _previous_listed_files,
)
from app.knowledge.intent import IntentDecision, InvalidIntent, fallback_intent, parse_intent
from app.knowledge.models import ConversationMessage, Document
from app.knowledge.questions import (
    ANSWER_MODEL,
    PLANNER_MODEL,
    RETRIEVAL_STATUS_BELOW_THRESHOLD,
    RETRIEVAL_STATUS_NO_COMPATIBLE_EMBEDDINGS,
    RETRIEVAL_STATUS_NO_INDEXED_CONTENT,
    RETRIEVAL_STATUS_SUFFICIENT,
    AIProviderUnavailable,
    Evidence,
    GeneratedAnswer,
    QuestionResult,
    QuestionService,
    SemanticProvider,
    _number_answer_sources,
    _validate_citations,
    request_deadline,
)
from app.knowledge.space_seals import seal_result
from app.knowledge.untrusted import sanitize_label, strip_invisible
from app.library.models import LibraryNode
from app.library.service import CatalogFileSnapshot, LibraryService, SyncAccessDenied
from app.spaces.filter import narrowed_to_spaces
from app.workspaces.models import WorkspaceFolder

INVENTORY_PAGE_SIZE = 100
INVENTORY_MAX_ITEMS = 500
MAX_SYNTHESIS_SOURCES = 24
MAX_SYNTHESIS_CATALOG_ITEMS = 200
# Files read one by one by compare_files / extract_table; more would exceed the synthesis budget.
MAX_COMPARED_FILES = 6
MAX_TABLE_FILES = 10
TOPIC_EVIDENCE_MIN_CHARS = 20
TOPIC_EVIDENCE_MAX_CHARS = 600
TOPIC_EVIDENCE_MIN_WORDS = 3
# Document.index_status values meaning the provider no longer has the file (a revocation of the
# cited evidence); every other non-indexed state is an index problem, not an authorization change.
# Production only ever writes "removed"; "deleted" is kept for the test fixtures that mark a
# document withdrawn with that spelling.
WITHDRAWN_STATUSES = frozenset({"deleted", "removed"})
logger = logging.getLogger("document_intelligence.agent")


def _normalize_topic_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", strip_invisible(text)).split())


@contextmanager
def _observed_phase(phase: str, deadline: float):
    started_at = time.monotonic()
    failure_kind = None
    try:
        yield
    except AIProviderUnavailable as error:
        failure_kind = (
            "agent_deadline" if str(error) == "document agent deadline exceeded"
            else "provider_deadline_preflight" if str(error) == "AI provider deadline exceeded"
            else "provider_unavailable"
        )
        raise
    except Exception:
        failure_kind = "internal_error"
        raise
    finally:
        log_agent_phase(
            logger, phase=phase, started_at=started_at,
            deadline=deadline, failure_kind=failure_kind,
        )


@dataclass(frozen=True)
class ToolResult:
    name: str
    payload: dict[str, object]
    question_result: QuestionResult | None = None
    # Indexed files behind a catalog answer. Kept out of the payload so source
    # URLs never reach the model; they only become the answer's citations.
    citations: tuple[Evidence, ...] = ()
    # (item id, leading indexed chunks) per file whose content was asked for; kept out of the
    # payload so the byte-bounded tool results stay small. Input of the per-file summaries.
    file_chunks: tuple[tuple[str, tuple[str, ...]], ...] = ()
    file_document_ids: tuple[tuple[str, UUID], ...] = ()


@runtime_checkable
class IntentClassifierAdapter(Protocol):
    def classify_intent(
        self, *, question: str, history: list[dict[str, object]], context: dict[str, object],
        model: str = ...,
    ) -> dict[str, object]: ...


@runtime_checkable
class SynthesisAdapter(Protocol):
    def synthesize_answer(
        self, *, question: str, intent: str, sources: list[Evidence], catalog: list[dict[str, object]],
        model: str = ..., previous_answer: str = ...,
    ) -> GeneratedAnswer: ...


@runtime_checkable
class FileSummaryAdapter(Protocol):
    def summarize_file_briefs(
        self, *, question: str, files: list[dict[str, object]], target_chars: int, model: str = ...,
    ) -> dict[int, str]: ...


@runtime_checkable
class FileTopicAdapter(Protocol):
    def analyze_file_topics(
        self, *, question: str, files: list[dict[str, object]], model: str = ...,
    ) -> dict[int, dict[str, object]]: ...


@dataclass(frozen=True)
class FileSummaries:
    """Per-file summaries of a catalog answer: one batched call to a cheap model.

    The length is a target written into the prompt, never a hard cut; when the call
    fails or times out each file falls back to its leading indexed text, ended at a sentence.
    """

    target_chars: int = 350
    model: str = PLANNER_MODEL
    timeout_seconds: float = 8.0


@dataclass(frozen=True)
class AgentLimits:
    max_result_bytes: int = 48_000
    max_seconds: int = 25


@dataclass(frozen=True)
class FlowModels:
    """Models of the classify and synthesize stages."""

    planner_model: str = PLANNER_MODEL
    synthesis_model: str = ANSWER_MODEL
    # The classifier is one short call; past this the request falls back to a relevance search.
    intent_timeout_seconds: float = 8.0


class PlanRejected(ValueError):
    """The decided intent cannot run with the resolved targets; answer by relevance instead."""


class LibraryToolExecutor:
    """Typed local-catalog tools.  Every invocation is tenant/member scoped."""

    def __init__(self, session: Session, provider: SemanticProvider):
        self.session, self.provider = session, provider

    def list_library_children(
        self, *, scope: OrganizationScope, user_id: UUID, providers: list[str], mentions: list[tuple[str, UUID]],
        parent_id: UUID, page: int = 1, page_size: int = 50, include_excerpts: bool = False,
    ) -> ToolResult:
        if not 1 <= page <= 10_000 or not 1 <= page_size <= 100:
            raise ValueError("invalid direct-child page")
        items, total = LibraryService(self.session).catalog_children(
            scope=scope, user_id=user_id, providers=providers, mentions=mentions,
            parent_id=parent_id, page=page, page_size=page_size,
        )
        snapshots = {
            snapshot.id: snapshot
            for snapshot in LibraryService(self.session).catalog_file_snapshots(
                scope=scope,
                user_id=user_id,
                providers=providers,
                node_ids=[item.id for item in items if item.kind == "file"],
                validate_references=False,
            )
        }
        return ToolResult(
            "list_library_children",
            {
                "semantics": "direct_children_local_catalog_snapshot",
                "items": [
                    {
                        "id": str(item.id),
                        "kind": item.kind,
                        "name": item.name,
                        "parent_id": str(item.parent_id) if item.parent_id else None,
                        **(
                            {"index_status": snapshots[item.id].index_status}
                            if item.kind == "file" and item.id in snapshots
                            else {}
                        ),
                        **(
                            {"excerpt": snapshots[item.id].excerpt}
                            if include_excerpts and item.kind == "file" and item.id in snapshots
                            else {}
                        ),
                    }
                    for item in items
                ],
                "page": page, "page_size": page_size, "total": total,
            },
            citations=_snapshot_citations(
                snapshots[item.id] for item in items if item.id in snapshots
            ),
            file_chunks=tuple(
                (str(item.id), snapshots[item.id].chunks) for item in items if item.id in snapshots
            ) if include_excerpts else (),
        )

    def search_library(
        self, *, scope: OrganizationScope, user_id: UUID, providers: list[str],
        mentions: list[tuple[str, UUID]], query: str,
    ) -> ToolResult:
        items = LibraryService(self.session).catalog_search(
            scope=scope, user_id=user_id, providers=providers, mentions=mentions, query=query, limit=50
        )
        snapshots = LibraryService(self.session).catalog_file_snapshots(
            scope=scope, user_id=user_id, providers=providers,
            node_ids=[item.id for item in items if item.kind == "file"], validate_references=False,
        )
        return ToolResult(
            "search_library",
            {
                "semantics": "local_catalog_name_search_not_remote_inventory",
                "items": [{"id": str(item.id), "kind": item.kind, "name": item.name} for item in items],
            },
            citations=_snapshot_citations(snapshots),
        )

    def retrieve_evidence(
        self, *, scope: OrganizationScope, user_id: UUID, question: str, providers: list[str], mentions: list[tuple[str, UUID]],
        answer_mode: str | None = None, retrieval_question: str | None = None,
    ) -> ToolResult:
        # ask_selection resolves the current catalog again, so stored references
        # cannot retain access after a membership, provider, or folder change.
        result = QuestionService(self.session, self.provider).ask_selection(
            scope=scope, user_id=user_id, question=question, providers=providers, mentions=mentions,
            answer_mode=answer_mode, retrieval_question=retrieval_question,
        )
        return ToolResult(
            "retrieve_evidence",
            {
                "retrieval_status": result.retrieval_status,
                "citation_count": len(result.citations),
                "citations": [_evidence_payload(item) for item in result.citations],
            },
            result,
        )

    def summarize_documents(
        self, *, scope: OrganizationScope, user_id: UUID, question: str, providers: list[str], mentions: list[tuple[str, UUID]],
        answer_mode: str | None = None,
    ) -> ToolResult:
        result = QuestionService(self.session, self.provider).ask_selection(
            scope=scope, user_id=user_id, question=question, providers=providers, mentions=mentions,
            answer_mode=answer_mode,
        )
        return ToolResult(
            "summarize_documents",
            {
                "retrieval_status": result.retrieval_status,
                "citation_count": len(result.citations),
                "answer": result.answer,
            },
            result,
        )


@dataclass(frozen=True)
class AgentRequest:
    """One authorized question; scope comes from the request, never from a model."""

    scope: OrganizationScope
    user_id: UUID
    question: str
    providers: list[str]
    mentions: list[tuple[str, UUID]]
    # Narrowing requested by the caller (a filter, never a grant); the model cannot set it.
    space_ids: tuple[UUID, ...] | None = None


# User-visible progress of one answer, in order. A phase never goes back: fallbacks that retrieve or
# synthesize again stay on the furthest phase already shown.
PHASES = ("understanding", "searching", "reading", "writing")
PhaseCallback = Callable[[str, dict], None]


class _PhaseEmitter:
    """Reports phases to the caller's callback; a failing callback never affects the answer."""

    def __init__(self, on_phase: PhaseCallback | None = None):
        self.on_phase, self.rank = on_phase, -1

    def __call__(self, phase: str, **data: int) -> None:
        rank = PHASES.index(phase)
        if self.on_phase is None or rank <= self.rank:
            return
        self.rank = rank
        try:
            self.on_phase(phase, data)
        except Exception:
            logger.warning("agent phase callback failed", exc_info=True)

    def writing_from(self, passages: int) -> None:
        if passages:
            self("reading", passages=passages)
        self("writing")


class _PhaseProvider:
    """The same provider, announcing the model calls that happen inside the retrieval tools."""

    def __init__(self, provider: SemanticProvider, emit: _PhaseEmitter):
        self._provider, self._emit = provider, emit

    def __getattr__(self, name: str):
        return getattr(self._provider, name)

    def answer(self, *, question: str, evidence: list[Evidence]):
        self._emit.writing_from(len(evidence))
        return self._provider.answer(question=question, evidence=evidence)

    def summarize_documents(self, *, question: str, evidence: list[Evidence]):
        self._emit.writing_from(len(evidence))
        return self._provider.summarize_documents(question=question, evidence=evidence)


class AgentService:
    """The single document-agent flow, in four stages with narrow interfaces:

    1. classify: a small model maps the message to a closed IntentDecision;
    2. execute: the decided local tools run, each one tenant/member scoped;
    3. synthesize: one grounded call writes the answer from the tool outputs;
    4. cite: the answer always carries the documents it used, with their links.

    A model failure never ends in a silent empty answer: the classifier falls back to a
    relevance search, an unverifiable synthesis keeps the extractive or per-file answer,
    and missing evidence yields an honest answer that lists the consulted files as Fontes.
    """

    def __init__(
        self, session: Session, provider: SemanticProvider, limits: AgentLimits,
        models: FlowModels | None = None, file_summaries: FileSummaries | None = None,
    ):
        self.session, self.provider, self.limits = session, provider, limits
        self.models = models or FlowModels()
        self.file_summaries = file_summaries or FileSummaries()
        self.tools = LibraryToolExecutor(session, provider)
        self._emit = _PhaseEmitter()

    def ask(
        self,
        *,
        scope: OrganizationScope,
        user_id: UUID,
        question: str,
        providers: list[str],
        mentions: list[tuple[str, UUID]],
        history: list[ConversationMessage],
        space_ids: Collection[UUID] | None = None,
        on_phase: PhaseCallback | None = None,
    ) -> tuple[QuestionResult, list[dict[str, object]], list[dict[str, str]]]:
        self._emit = _PhaseEmitter(on_phase)
        # Only the tools' provider is wrapped: their model calls are where "reading" and "writing" happen.
        self.tools.provider = self.provider if on_phase is None else _PhaseProvider(self.provider, self._emit)
        # Every library/retrieval call below resolves access under this request's Space filter.
        with narrowed_to_spaces(space_ids):
            result, tool_results, references = self._ask(scope, user_id, question, providers, mentions, history, space_ids)
            return seal_result(self.session, scope, user_id, result), tool_results, references

    def _ask(
        self, scope, user_id, question, providers, mentions, history, space_ids,
    ) -> tuple[QuestionResult, list[dict[str, object]], list[dict[str, str]]]:
        deadline = time.monotonic() + self.limits.max_seconds
        self._emit("understanding")
        request = AgentRequest(
            scope, user_id, question, providers, list(mentions),
            tuple(space_ids) if space_ids is not None else None,
        )
        # Provenance is rechecked against today's authorization before anything reaches the AI.
        excluded, usable_nodes = self._revalidate_memory(request, history)
        conversation = ConversationState.from_history(history, excluded=excluded)
        if not conversation.listed_files:
            cited = _previous_cited_files(self.session, history, scope.organization_id)
            if excluded and usable_nodes is not None:
                cited = [entry for entry in cited if entry[0] in usable_nodes]
            conversation = replace(
                conversation, listed_files=cited, listing_excluded=_latest_answer_index(history) in excluded,
            )
        decision = self.classify(request, conversation, deadline=deadline)
        with request_deadline(deadline):
            run = self.execute(decision, request, conversation, deadline=deadline)
        with request_deadline(deadline):
            cited = self.cite(run)
        return run.finish(cited)

    def _revalidate_memory(
        self, request: AgentRequest, history: list[ConversationMessage],
    ) -> tuple[frozenset[int], set[UUID] | None]:
        """Indexes of earlier answers whose cited documents are not (all) authorized now.

        Only the answers the flow can actually use are checked: the planner window, the latest
        answer (previous_answer) and the one that carries the file listing. An answer is excluded
        whole, not just the denied sentence: it can paraphrase the revoked source anywhere. Two cases
        count: a cited document is gone from the current scope (removed, folder/provider/membership
        denied, withdrawn index); or the request restricts the selection to part of what the answer
        cited, so the rest would leak into the narrower scope. An answer unrelated to a newly chosen
        selection is plain history and stays (owner decision P2).

        Also returns the file nodes still authorized; None when the current authorization could not
        be resolved (everything checked is then excluded and the later stages raise the real denial).
        """
        used = set(range(max(len(history) - MAX_PLANNER_HISTORY_MESSAGES, 0), len(history)))
        used.update(index for index in (_latest_answer_index(history), _previous_listed_files(history)[1])
                    if index is not None)
        provenance: dict[int, tuple[set[UUID], set[UUID]]] = {}
        for index in sorted(used):
            if history[index].role == "assistant":
                documents, nodes = _answer_provenance(history[index])
                if documents or nodes:
                    provenance[index] = (documents, nodes)
        listed, listing_index = _previous_listed_files(history)
        inventory = {node_id: folder for node_id, folder, _name in listed if folder}
        if not provenance and not inventory:
            return frozenset(), set()
        organization_id = request.scope.organization_id
        library = LibraryService(self.session)

        def authorized(mentions: list[tuple[str, UUID]], all_nodes: dict[UUID, LibraryNode] | None = None):
            return library.authorized_catalog(
                scope=request.scope, user_id=request.user_id, providers=request.providers,
                mentions=mentions, all_nodes=all_nodes,
            )

        try:
            catalog = authorized([])
        except (SyncAccessDenied, ValueError):
            unresolved = set(provenance)
            if inventory and listing_index is not None:
                unresolved.add(listing_index)
            return frozenset(unresolved), None
        allowed, admitted_folders = catalog.nodes, catalog.folder_ids
        cited_ids = {document for documents, _nodes in provenance.values() for document in documents}
        listed_externals = {
            allowed[node_id].external_id for _documents, nodes in provenance.values()
            for node_id in nodes if node_id in allowed
        }
        rows = list(self.session.execute(
            select(
                Document.id, Document.workspace_folder_id, WorkspaceFolder.source_id,
                Document.external_file_id, Document.index_status,
            )
            .join(WorkspaceFolder, WorkspaceFolder.id == Document.workspace_folder_id)
            .where(
                Document.organization_id == organization_id, WorkspaceFolder.organization_id == organization_id,
                or_(Document.id.in_(cited_ids), Document.external_file_id.in_(listed_externals)),
            )
        ))
        # A failed or pending index is not a revocation (ADR-0007: retained index, no new ACL); a
        # provider-side deletion is. A document counts only inside a folder admitted today: a ready
        # sibling folder of the same source does not vouch for a denied one.
        live = {
            (source, external) for _id, folder, source, external, status in rows
            if folder in admitted_folders and status not in WITHDRAWN_STATUSES
        }
        known = {(source, external) for _id, _folder, source, external, _status in rows}

        def usable(nodes_in_scope: dict[UUID, LibraryNode]) -> tuple[set[UUID], set[UUID]]:
            """(documents, file nodes) readable inside this node set."""
            files = {
                (node.source_id, node.external_id): node.id for node in nodes_in_scope.values()
                if node.kind == "file" and ((node.source_id, node.external_id) in live
                                            or (node.source_id, node.external_id) not in known)
            }
            documents = {
                document_id for document_id, folder, source, external, status in rows
                if document_id in cited_ids and folder in admitted_folders and status not in WITHDRAWN_STATUSES
                and (source, external) in files
            }
            return documents, set(files.values())

        documents_now, nodes_now = usable(allowed)
        selected: tuple[set[UUID], set[UUID]] | None = None
        excluded = set()
        # A listed file that left its listed folder (same source, so the catalog still admits it) is an
        # inventory reference the later snapshot check denies as a whole; its name must not reach the AI
        # in the meantime, so the answer that carries the listing is kept out like a revoked one.
        if listing_index is not None and any(
            node_id not in catalog.all_nodes
            or library._node_path(catalog.all_nodes[node_id], catalog.all_nodes) is None
            or folder not in catalog.all_nodes
            or not library._descends_from(catalog.all_nodes[node_id], catalog.all_nodes[folder], catalog.all_nodes)
            for node_id, folder in inventory.items()
        ):
            excluded.add(listing_index)
        for index, (documents, nodes) in provenance.items():
            if not documents <= documents_now or not nodes <= nodes_now:
                excluded.add(index)
                continue
            if request.mentions:
                if selected is None:
                    try:
                        selected = usable(authorized(request.mentions, catalog.all_nodes).nodes)
                    except (SyncAccessDenied, ValueError):
                        return frozenset(set(provenance) | excluded), None
                inside = len(documents & selected[0]) + len(nodes & selected[1])
                if inside and not (documents <= selected[0] and nodes <= selected[1]):
                    excluded.add(index)
        return frozenset(excluded), nodes_now

    # Stage 1 -----------------------------------------------------------------

    def classify(
        self, request: AgentRequest, conversation: ConversationState, *, deadline: float,
    ) -> IntentDecision:
        """The provider's LLM classifier decides within the intent deadline; if it fails, the
        request falls back to a relevance search."""
        mentions = request.mentions
        adapters = [self.provider] if isinstance(self.provider, IntentClassifierAdapter) else []
        context = {
            "mentioned_folders": sum(kind == "folder" for kind, _ in mentions),
            "mentioned_files": sum(kind == "file" for kind, _ in mentions),
            # Names only (the user already saw them); ids and URLs never reach the model.
            # Omitted with an excluded answer: its listing can name files that are no longer authorized.
            "previous_answer_listed_files": (
                [] if conversation.listing_excluded
                else [name for _id, _folder, name in conversation.listed_files]
            ),
            "previous_turn_had_files": bool(conversation.previous_turn_mentions),
            "has_previous_answer": conversation.previous_answer is not None,
            "previous_selection_empty": conversation.empty_selection,
        }
        intent_deadline = min(deadline, time.monotonic() + self.models.intent_timeout_seconds)
        for adapter in adapters:
            if time.monotonic() >= intent_deadline:
                break
            started_at = time.monotonic()
            try:
                with _observed_phase("intent_classifier", intent_deadline), request_deadline(intent_deadline):
                    raw = adapter.classify_intent(
                        question=request.question, history=conversation.recent_messages, context=context,
                        model=self.models.planner_model,
                    )
                return parse_intent(raw, listed_files=len(conversation.listed_files), mentioned=len(mentions),
                                    empty_selection=conversation.empty_selection)
            except (AIProviderUnavailable, InvalidIntent, ValueError, TypeError, KeyError) as error:
                log_agent_phase(
                    logger, phase="intent_fallback", started_at=started_at, deadline=intent_deadline,
                    failure_kind=(
                        "provider_unavailable" if isinstance(error, AIProviderUnavailable) else "invalid_output"
                    ),
                )
        return fallback_intent(has_mentions=bool(mentions))

    # Stage 2 -----------------------------------------------------------------

    def execute(
        self, decision: IntentDecision, request: AgentRequest, conversation: ConversationState, *,
        deadline: float,
    ) -> AgentRun:
        """Run the tools of the decided intent; a plan the tools cannot serve falls back to relevance."""
        targets = self._resolve_targets(decision, request.mentions, conversation)
        intent = decision.intent
        if intent == "conversation" and targets:
            # Attached files mean the message is about them, whatever its wording.
            intent = "ask_content"
        if (
            intent == "restructure_previous" and conversation.previous_answer is None
            and not conversation.memory_excluded
        ):
            # An excluded answer is not "missing": the request is rebuilt from the current sources.
            intent = "summarize_files"
        _require_time(deadline)
        reachable = (
            targets if intent in {"inventory_stats", "select_files_by_topic"}
            else self._reauthorize_listed(request, targets, conversation)
        )
        run = AgentRun(
            decision=decision, intent=intent, targets=reachable, conversation=conversation,
            unindexed_listed=len(targets) - len(reachable),
        )
        targets = reachable
        # A count only when it is exact: a folder or the whole library holds an unknown number of files.
        only_files = bool(targets) and all(kind == "file" for kind, _ in targets)
        self._emit("searching", **({"files": len(targets)} if only_files else {}))
        # A message that leans on the conversation has nothing left to lean on when its files are
        # unreadable, or when the answer it refers to was excluded: no widening to the whole library.
        refers_to_history = decision.target in {"previous_ordinals", "previous_answer_files"} or (
            conversation.memory_excluded and not request.mentions and (
                decision.target == "previous_turn_files" or decision.intent == "restructure_previous"
            )
        )
        if not targets and intent not in {"conversation", "inventory_stats", "select_files_by_topic"} and refers_to_history:
            # Every file the message points at was listed without indexed content.
            run.answer = self._honest_insufficient(
                QuestionResult(None, "insufficient_evidence", [], RETRIEVAL_STATUS_NO_INDEXED_CONTENT), request, [],
            )
            return run
        started_at = time.monotonic()
        try:
            run.answer = self._handlers[intent](self, run, request, deadline)
        except PlanRejected:
            log_agent_phase(
                logger, phase="plan_fallback", started_at=started_at, deadline=deadline,
                failure_kind="plan_rejected",
            )
            run.fallback = "plan_rejected"
            run.answer = self._ask_content(run, request, deadline)
        return run

    def _resolve_targets(
        self, decision: IntentDecision, mentions: list[tuple[str, UUID]], conversation: ConversationState,
    ) -> list[tuple[str, UUID]]:
        """Turn the decided target into catalog node ids; the request's mentions stay authoritative."""
        if mentions:
            return mentions
        if conversation.empty_selection and decision.target != "library":
            return []
        listed = conversation.listed_files
        if decision.target in {"previous_ordinals", "previous_answer_files"} and listed:
            chosen = [listed[index - 1] for index in decision.ordinals] if decision.ordinals else listed
            return [("file", node_id) for node_id, _folder, _name in chosen]
        if decision.target != "library":
            return conversation.previous_turn_mentions or [
                ("file", node_id) for node_id, _folder, _name in listed
            ]
        return []

    def _reauthorize_listed(
        self, request: AgentRequest, targets: list[tuple[str, UUID]], conversation: ConversationState,
    ) -> list[tuple[str, UUID]]:
        """Files reused from an earlier folder listing must still be inside that folder and authorized.

        Listed files without indexed content are dropped: there is nothing in them to read.
        """
        if request.mentions:
            return targets
        folders = {node_id: folder for node_id, folder, _name in conversation.listed_files if folder}
        reused = {node_id: folders[node_id] for kind, node_id in targets if kind == "file" and node_id in folders}
        if not reused:
            return targets
        snapshots = LibraryService(self.session).catalog_file_snapshots(
            scope=request.scope, user_id=request.user_id, providers=request.providers,
            node_ids=list(reused), inventory_folder_ids=reused,
        )
        unreadable = {snapshot.id for snapshot in snapshots if snapshot.document_id is None}
        return [(kind, node_id) for kind, node_id in targets if node_id not in unreadable]

    def _conversation(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        # No tool runs; the files the conversation is about stay the answer's sources (stage 4).
        run.conversation_citations = self._reauthorized_citations(request, run.conversation.files())
        text = (
            "Se quiser, posso detalhar, resumir ou reorganizar a resposta anterior com base nos mesmos "
            "documentos, listados nas fontes abaixo. Também posso listar arquivos de uma pasta ou responder "
            "a outras perguntas sobre o conteúdo deles."
            if run.conversation_citations
            else "Posso ajudar com os documentos autorizados: listar os arquivos de uma pasta, resumir um "
            "arquivo ou responder perguntas sobre o conteúdo deles, sempre com as fontes. Mencione arquivos "
            "ou pastas com @ para restringir a consulta."
        )
        return QuestionResult(answer=text, confidence="supported", citations=[], retrieval_status="conversation")

    def _list_files(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        with_summaries = run.intent == "list_files_with_summaries"
        folders, files = run.folders(), run.files()
        if len(folders) == 1 and not files:
            with _observed_phase("inventory", deadline):
                listing = self._complete_inventory(
                    request, mentions=run.targets, parent_id=folders[0], deadline=deadline,
                    include_excerpts=with_summaries,
                )
        elif files and not folders:
            listing = self._file_snapshots(request, files)
        elif run.decision.tool == "search_library" and run.decision.query:
            listing = self.tools.search_library(
                scope=request.scope, user_id=request.user_id, providers=request.providers,
                mentions=run.targets, query=run.decision.query,
            )
        elif not run.targets:
            listing = self._catalog_inventory(run, request)
        else:
            raise PlanRejected("listing needs one folder, files, or a name search")
        if _json_size([{"name": listing.name, "result": listing.payload}]) > self.limits.max_result_bytes:
            raise AIProviderUnavailable("document agent result exceeds configured byte limit")
        run.add(listing)
        if not with_summaries:
            return _catalog_question_result(listing)
        if listing.name == "catalog_inventory":
            # Every file gets a row; global synthesis is bounded to 24 sources and
            # cannot serve as a complete library listing.
            listing = replace(listing, payload={**listing.payload, "items": [
                {**item, "excerpt": None} for item in listing.payload["items"]
            ]})
            return self._catalog_answer(listing, question=request.question, deadline=deadline)
        return (
            self._synthesize(run, request, deadline=deadline)
            or self._catalog_answer(listing, question=request.question, deadline=deadline)
        )

    def _catalog_inventory(self, run: AgentRun, request: AgentRequest) -> ToolResult:
        if run.conversation.empty_selection and not request.mentions and run.decision.target != "library":
            LibraryService(self.session).require_member(scope=request.scope, user_id=request.user_id)
            return ToolResult("catalog_inventory", {
                "semantics": "authorized_local_file_inventory", "items": [],
                "total": 0, "returned": 0, "truncated": False,
            })
        folders = {
            node_id: folder for node_id, folder, _name in run.conversation.listed_files if folder
        } if not request.mentions else {}
        nodes, total = LibraryService(self.session).catalog_inventory(
            scope=request.scope, user_id=request.user_id, providers=request.providers,
            mentions=run.targets, limit=INVENTORY_MAX_ITEMS, inventory_folder_ids=folders,
        )
        listing = self._file_snapshots(request, [node.id for node in nodes])
        payload = {
            **listing.payload, "semantics": "authorized_local_file_inventory",
            "total": total, "returned": len(nodes), "truncated": total > len(nodes),
        }
        # Content lives in file_chunks, outside the small, persisted tool payload.
        payload["items"] = [
            {key: value for key, value in item.items() if key != "excerpt"}
            for item in payload["items"]
        ]
        # Retain folder provenance when a statistics answer carries the selection forward.
        for item in payload["items"]:
            parent = folders.get(UUID(item["id"]))
            if parent:
                item["folder_id"] = str(parent)
        if run.folders() and len(run.folders()) == 1:
            payload["inventory_folder_id"] = str(run.folders()[0])
        def result_size():
            return _json_size([{"name": "catalog_inventory", "result": payload}])

        if result_size() > self.limits.max_result_bytes:
            # Byte bounds are another partial-list condition, not an invented complete count.
            while payload["items"] and result_size() > self.limits.max_result_bytes:
                payload["items"].pop()
                payload["returned"] = len(payload["items"])
                payload["truncated"] = True
            if result_size() > self.limits.max_result_bytes:
                raise AIProviderUnavailable("document agent result exceeds configured byte limit")
            kept = {item["id"] for item in payload["items"]}
            document_ids = {document_id for node_id, document_id in listing.file_document_ids if node_id in kept}
            listing = replace(listing,
                              citations=tuple(item for item in listing.citations if item.document_id in document_ids),
                              file_chunks=tuple(item for item in listing.file_chunks if item[0] in kept),
                              file_document_ids=tuple(item for item in listing.file_document_ids if item[0] in kept))
        return replace(listing, name="catalog_inventory", payload=payload)

    def _topic_assessments(
        self, listing: ToolResult, question: str, deadline: float,
    ) -> dict[str, dict[str, object]]:
        """Assess every readable file, not a global semantic top-k; validate file-local quotes.

        A missing/invalid assessment is unknown, never a negative match. A shared timeout
        bounds all batches; no extra calls start after it expires. Quote checks establish
        normalized file-local provenance and minimum substance, not semantic entailment.
        """
        adapter = self.provider
        if not isinstance(adapter, FileTopicAdapter):
            return {}
        chunks = dict(listing.file_chunks)
        files = [item for item in listing.payload["items"] if chunks.get(item["id"])]
        files = [item for item in files if not all(
            _normalize_topic_text(text).casefold() in {
                _normalize_topic_text(item["name"]).casefold(),
                _normalize_topic_text(item["name"].rsplit(".", 1)[0]).casefold(),
            } for text in chunks[item["id"]]
        )]
        assessed = {}
        call_deadline = min(deadline, time.monotonic() + self.file_summaries.timeout_seconds)
        for start in range(0, len(files), 10):
            if time.monotonic() >= call_deadline:
                break
            batch = files[start:start + 10]
            try:
                with _observed_phase("file_topics", call_deadline), request_deadline(call_deadline):
                    generated = adapter.analyze_file_topics(
                        question=question,
                        files=[{"name": item["name"], "chunks": list(chunks[item["id"]])} for item in batch],
                        model=self.file_summaries.model,
                    )
            except (AIProviderUnavailable, ValueError, TypeError, AttributeError):
                continue
            for index, item in enumerate(batch, 1):
                entry = generated.get(index) if isinstance(generated, dict) else None
                if not isinstance(entry, dict) or type(entry.get("matches")) is not bool:
                    continue
                quote, topic = entry.get("evidence"), entry.get("topic")
                if not isinstance(quote, str) or not isinstance(topic, str) or not topic.strip():
                    continue
                quote = _normalize_topic_text(quote)
                words = re.findall(r"[^\W\d_]+", quote)
                if (
                    not TOPIC_EVIDENCE_MIN_CHARS <= len(quote) <= TOPIC_EVIDENCE_MAX_CHARS
                    or sum(len(word) >= 2 for word in words) < TOPIC_EVIDENCE_MIN_WORDS
                    or not any(
                        quote.casefold() in _normalize_topic_text(text).casefold()
                        for text in chunks[item["id"]]
                    )
                ):
                    continue
                assessed[item["id"]] = {"matches": entry["matches"], "topic": sanitize_label(topic)[:100], "evidence": quote}
        return assessed

    def _inventory_stats(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        listing = self._catalog_inventory(run, request)
        run.add(listing)
        items = listing.payload["items"]
        total = listing.payload["total"]
        indexed = sum(item["index_status"] == "indexed" for item in items)
        assessed = self._topic_assessments(listing, request.question, deadline)
        citations = []
        groups = Counter(entry["topic"] for entry in assessed.values())
        direct_folder_inventory = bool(run.folders() or (
            not request.mentions and run.decision.target != "library" and (
                run.conversation.direct_folder_inventory
                or any(item.get("folder_id") for item in items)
            )
        ))
        answer = f"São {total} arquivos na seleção do catálogo local autorizado."
        if direct_folder_inventory:
            answer += "\nNas pastas selecionadas, considero somente os arquivos diretamente nelas; esta contagem não inclui subpastas."
        answer += f"\nDos {len(items)} arquivos consultados: {indexed} com conteúdo indexado e {len(items) - indexed} sem conteúdo indexado disponível."
        if groups:
            answer += "\n\nTemas identificados no conteúdo disponível (um tema principal por arquivo):"
            for topic, count in groups.most_common():
                ids = [item["id"] for item in items if assessed.get(item["id"], {}).get("topic") == topic]
                sources = self._topic_citations(listing, ids, assessed)
                first = len(citations) + 1
                citations.extend(sources)
                markers = ", ".join(str(i) for i in range(first, len(citations) + 1))
                answer += f"\n- {topic}: {count} arquivo(s) (fontes {markers})."
        unknown = len(items) - len(assessed)
        if unknown:
            answer += f"\n\nNão foi possível avaliar os temas de {unknown} arquivo(s); isso não indica ausência de um tema."
        truncated = bool(listing.payload["truncated"] or (not request.mentions and run.conversation.listing_truncated))
        if truncated:
            answer += "\n\nA listagem consultada é parcial; os temas e estados acima cobrem apenas os arquivos consultados. O número não representa todo o Drive."
        # Catalog references carry the selection forward. Content citations are relevant
        # only to assessed themes, not to the deterministic catalog count.
        return QuestionResult(answer, "supported", citations, "catalog",
                              resolved_context={"inventory_total": total, "inventory_returned": len(items), "inventory_truncated": truncated,
                                                "inventory_scope": "direct_folder_files" if direct_folder_inventory else "catalog_selection"})

    def _topic_citations(
        self, listing: ToolResult, ids: list[str], assessed: dict[str, dict[str, object]],
    ) -> list[Evidence]:
        by_document = {item.document_id: item for item in listing.citations}
        by_node = {node_id: by_document[document_id]
                   for node_id, document_id in listing.file_document_ids if document_id in by_document}
        return [replace(by_node[node_id], excerpt=assessed[node_id]["evidence"])
                for node_id in ids if node_id in by_node]

    def _select_files_by_topic(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        listing = self._catalog_inventory(run, request)
        assessed = self._topic_assessments(listing, run.decision.standalone_query or request.question, deadline)
        items = listing.payload["items"]
        selected = [item for item in items if assessed.get(item["id"], {}).get("matches") is True]
        ids = [item["id"] for item in selected]
        citations = self._topic_citations(listing, ids, assessed)
        run.add(replace(listing, name="select_files_by_topic", payload={**listing.payload, "items": selected}, citations=tuple(citations)))
        answer = f"Encontrei {len(selected)} de {len(items)} arquivos consultados sobre o tema."
        for index, item in enumerate(selected, 1):
            quote = _sentence_preview(assessed[item["id"]]["evidence"], 250)
            answer += f"\n- {sanitize_label(item['name'])}: {quote} (fonte {index})."
        unknown = len(items) - len(assessed)
        if unknown:
            answer += f"\n\nNão foi possível avaliar {unknown} arquivo(s); a seleção pode estar incompleta."
        truncated = bool(listing.payload["truncated"] or (not request.mentions and run.conversation.listing_truncated))
        if truncated:
            answer += "\n\nA listagem de origem é parcial; esta seleção cobre somente os arquivos consultados."
        answer += "\n\nA seleção considera o conteúdo indexado disponível para análise, que pode não cobrir todas as partes dos arquivos."
        return QuestionResult(answer, "supported" if selected else "insufficient_evidence", citations, "catalog",
                              resolved_context={"inventory_truncated": truncated, "topic_evaluated": len(assessed), "topic_unknown": unknown})

    def _summarize_files(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        if not run.targets:
            raise PlanRejected("nothing selected to summarize")
        if len(run.files()) > 1 and not run.folders():
            with _observed_phase("tool_execution", deadline):
                listing = self._file_snapshots(request, run.files())
            run.add(listing)
            return self._catalog_answer(listing, question=request.question, deadline=deadline)
        return self._summary_or_honest(run, request, deadline)

    def _restructure_previous(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        if not run.targets:
            raise PlanRejected("restructure needs the files of the previous turn")
        with _observed_phase("tool_execution", deadline):
            run.add(self.tools.retrieve_evidence(
                scope=request.scope, user_id=request.user_id, question=request.question,
                providers=request.providers, mentions=run.targets, answer_mode="evidence",
            ))
        previous_answer = run.conversation.previous_answer or ""
        if run.conversation.memory_excluded and not previous_answer:
            # The earlier answer is out; what gets restructured is the current evidence itself.
            previous_answer = _evidence_draft(_synthesis_sources(run.results))
        synthesized = self._synthesize(run, request, deadline=deadline, previous_answer=previous_answer)
        if synthesized is not None:
            return synthesized
        # The model could not restructure verifiably: the evaluated per-file summary is the next best.
        return self._summary_or_honest(run, request, deadline)

    def _per_file_evidence(
        self, run: AgentRun, request: AgentRequest, files: list[UUID], question: str, deadline: float,
    ) -> None:
        """One retrieval per file, so each file contributes its own evidence to the synthesis."""
        for node_id in files:
            _require_time(deadline)
            with _observed_phase("tool_execution", deadline):
                run.add(self.tools.retrieve_evidence(
                    scope=request.scope, user_id=request.user_id, question=question,
                    providers=request.providers, mentions=[("file", node_id)], answer_mode="evidence",
                ))

    def _document_dates(self, sources: list[Evidence]) -> ToolResult | None:
        """Names and modification dates of the documents behind the sources (no ids or URLs)."""
        ids = list(dict.fromkeys(item.document_id for item in sources))
        if not ids:
            return None
        rows = self.session.execute(
            select(Document.id, Document.name, Document.modified_at).where(Document.id.in_(ids))
        ).all()
        items = [
            {"name": sanitize_label(name), "kind": "file", "modified_at": modified.isoformat() if modified else "unknown"}
            for _id, name, modified in sorted(rows, key=lambda row: ids.index(row[0]))
        ]
        return ToolResult("document_dates", {"items": items})

    def _extractive_by_file(self, run: AgentRun, request: AgentRequest, intro: str) -> QuestionResult:
        """Cited excerpts grouped by file: the answer when the model cannot compose a verified one."""
        sources = _synthesis_sources(run.results)
        if not sources:
            return self._honest_insufficient(None, request, run.targets)
        lines = [intro]
        for index, item in enumerate(sources, 1):
            lines.append(f"- {sanitize_label(item.document_name)}: {_sentence_preview(item.excerpt, 250)} [{index}]")
        return QuestionResult("\n".join(lines), "supported", sources, RETRIEVAL_STATUS_SUFFICIENT)

    def _compare_files(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        files = run.files()[:MAX_COMPARED_FILES]
        if len(files) < 2:
            raise PlanRejected("comparison needs at least two files")
        question = run.decision.standalone_query or request.question
        self._per_file_evidence(run, request, files, question, deadline)
        dates = self._document_dates(_synthesis_sources(run.results))
        if dates is not None:
            run.add(dates)
        synthesized = self._synthesize(run, request, deadline=deadline)
        if synthesized is None:
            return self._extractive_by_file(
                run, request, "Não consegui montar a comparação automaticamente. Trechos relevantes de cada arquivo:",
            )
        dated = [
            (item["modified_at"], item["name"]) for item in (dates.payload["items"] if dates else [])
            if item["modified_at"] != "unknown"
        ]
        if len({name for _date, name in dated}) > 1:
            latest_date, latest_name = max(dated)
            synthesized = replace(
                synthesized,
                answer=f"{synthesized.answer}\n\nMais recente pela data de modificação: "
                f"{sanitize_label(latest_name)} ({latest_date[:10]}).",
            )
        return synthesized

    def _extract_table(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        question = run.decision.standalone_query or request.question
        files = run.files()
        if files and not run.folders():
            self._per_file_evidence(run, request, files[:MAX_TABLE_FILES], question, deadline)
        else:
            with _observed_phase("tool_execution", deadline):
                run.add(self.tools.retrieve_evidence(
                    scope=request.scope, user_id=request.user_id, question=question,
                    providers=request.providers, mentions=run.targets, answer_mode="evidence",
                ))
        synthesized = self._synthesize(run, request, deadline=deadline)
        if synthesized is not None:
            return synthesized
        return self._extractive_by_file(
            run, request, "Não consegui montar a tabela automaticamente. Trechos relevantes por arquivo:",
        )

    def _draft_document(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        question = run.decision.standalone_query or request.question
        with _observed_phase("tool_execution", deadline):
            run.add(self.tools.retrieve_evidence(
                scope=request.scope, user_id=request.user_id, question=question,
                providers=request.providers, mentions=run.targets, answer_mode="evidence",
            ))
        synthesized = self._synthesize(run, request, deadline=deadline)
        if synthesized is not None:
            return synthesized
        return self._extractive_by_file(
            run, request, "Não consegui redigir o documento automaticamente. Trechos relevantes dos arquivos:",
        )

    def _ask_content(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        # The classifier resolves conversational references; retrieval and the answer
        # model must see the same autonomous question, rather than the raw ellipsis.
        question = run.decision.standalone_query or request.question
        with _observed_phase("tool_execution", deadline):
            retrieved = self.tools.retrieve_evidence(
                scope=request.scope, user_id=request.user_id, question=question,
                providers=request.providers, mentions=run.targets, answer_mode="content",
                retrieval_question=run.decision.retrieval_query or None,
            )
        run.add(retrieved)
        assert retrieved.question_result is not None
        if retrieved.question_result.answer:
            return retrieved.question_result
        files = run.files()
        if files and retrieved.question_result.retrieval_status == RETRIEVAL_STATUS_BELOW_THRESHOLD:
            # A question about an attached file often names no topic the embedding can match;
            # the file's own indexed text is still evidence the answer can be checked against.
            run.add(self._file_snapshots(request, files))
            synthesized = self._synthesize(run, request, deadline=deadline)
            if synthesized is not None:
                return synthesized
        return self._honest_insufficient(retrieved.question_result, request, run.targets)

    # Intent -> stage-2 handler; each one is a node of a future graph (see docs/agent-flow.md).
    _handlers: ClassVar[dict[str, Callable[[AgentService, AgentRun, AgentRequest, float], QuestionResult]]] = {
        "conversation": _conversation,
        "list_files": _list_files,
        "list_files_with_summaries": _list_files,
        "summarize_files": _summarize_files,
        "inventory_stats": _inventory_stats,
        "select_files_by_topic": _select_files_by_topic,
        "restructure_previous": _restructure_previous,
        "compare_files": _compare_files,
        "extract_table": _extract_table,
        "draft_document": _draft_document,
        "ask_content": _ask_content,
    }

    def _summary_or_honest(self, run: AgentRun, request: AgentRequest, deadline: float) -> QuestionResult:
        with _observed_phase("tool_execution", deadline):
            summary = self.tools.summarize_documents(
                scope=request.scope, user_id=request.user_id, question=request.question,
                providers=request.providers, mentions=run.targets, answer_mode="summary",
            )
        run.add(summary)
        assert summary.question_result is not None
        if summary.question_result.answer:
            return summary.question_result
        return self._honest_insufficient(summary.question_result, request, run.targets)

    # Stage 3 -----------------------------------------------------------------

    def _synthesize(
        self, run: AgentRun, request: AgentRequest, *, deadline: float, previous_answer: str = "",
    ) -> QuestionResult | None:
        """One grounded synthesis call; None when it cannot be verified against the evidence."""
        adapter = self.provider
        if not isinstance(adapter, SynthesisAdapter):
            return None
        sources = _synthesis_sources(run.results)
        catalog = _synthesis_catalog(run.results)
        if not sources and not catalog:
            return None
        self._emit.writing_from(len(sources))
        try:
            with _observed_phase("synthesis", deadline):
                generated = adapter.synthesize_answer(
                    question=request.question, intent=run.intent, sources=sources, catalog=catalog,
                    model=self.models.synthesis_model,
                    **({"previous_answer": previous_answer} if previous_answer else {}),
                )
        except AIProviderUnavailable:
            return None
        if not generated.text or generated.text.casefold().strip() == "insufficient evidence.":
            return None
        indexes = list(dict.fromkeys(generated.citation_indexes))
        cited = _validate_citations(indexes, sources) if indexes else []
        if (sources or previous_answer) and not cited:
            # Uncited or out-of-range markers cannot back the "Fontes" block.
            return None
        answer = _number_answer_sources(generated.text, indexes, sources, cited) if cited else generated.text
        only_catalog = all(result.question_result is None for result in run.results)
        return QuestionResult(
            answer=answer, confidence="supported", citations=cited,
            retrieval_status="catalog" if only_catalog else RETRIEVAL_STATUS_SUFFICIENT,
        )

    def _catalog_answer(self, result: ToolResult, *, question: str, deadline: float) -> QuestionResult:
        return _catalog_question_result(result, self._file_summaries(result, question=question, deadline=deadline))

    def _file_summaries(self, result: ToolResult, *, question: str, deadline: float) -> dict[str, str]:
        """Summary row text per file id whose content was asked for; none of it is invented."""
        items = result.payload.get("items", [])
        requested = [
            item for item in (items if isinstance(items, list) else [])
            if isinstance(item, dict) and "excerpt" in item and isinstance(item.get("id"), str)
            and isinstance(item.get("name"), str)
        ]
        if not requested:
            return {}
        chunks = dict(result.file_chunks)
        batch: list[tuple[str, str, list[str]]] = []
        for item in requested:
            texts = list(chunks.get(item["id"], ())) or (
                [item["excerpt"]] if isinstance(item.get("excerpt"), str) else []
            )
            texts = [text for text in texts if text.strip()]
            if texts:
                batch.append((item["id"], item["name"], texts))
        target = self.file_summaries.target_chars
        summaries = {item_id: _extractive_row(texts[0], target) for item_id, _name, texts in batch}
        adapter = self.provider
        if not batch or not isinstance(adapter, FileSummaryAdapter):
            return summaries
        call_deadline = min(deadline, time.monotonic() + self.file_summaries.timeout_seconds)
        try:
            with _observed_phase("file_summaries", call_deadline), request_deadline(call_deadline):
                generated = adapter.summarize_file_briefs(
                    question=question,
                    files=[{"name": name, "chunks": texts} for _item_id, name, texts in batch],
                    target_chars=target, model=self.file_summaries.model,
                )
        except (AIProviderUnavailable, TypeError, ValueError, AttributeError):
            return summaries
        for index, (item_id, _name, _texts) in enumerate(batch, 1):
            text = generated.get(index) if isinstance(generated, dict) else None
            complete = _complete_summary(text, target) if isinstance(text, str) else ""
            if complete:
                summaries[item_id] = complete
        return summaries

    # Stage 4 -----------------------------------------------------------------

    def cite(self, run: AgentRun) -> QuestionResult:
        """Every answer that used documents carries them as citations, with their links.

        The answer's own verified citations win; when a step produced text without
        them (a catalog-only synthesis, a per-file listing), the documents the tools
        read become the Fontes, and a conversation reply keeps the conversation's.
        """
        assert run.answer is not None
        answer = _with_unindexed_notice(
            run.answer, run.unindexed_listed if run.intent != "conversation" else 0,
        )
        # Statistics explicitly cite only assessed themes. An empty citation set is
        # intentional; the catalog references, not excerpts, support its file count.
        if answer.citations or run.intent == "inventory_stats":
            return answer
        consulted = _document_citations([
            *(item for result in run.results for item in result.citations),
            *(
                item for result in run.results if result.question_result is not None
                for item in result.question_result.citations
            ),
            *run.conversation_citations,
        ])
        return replace(answer, citations=consulted) if consulted else answer

    # Tools shared by the stages ----------------------------------------------

    def _reauthorized_citations(self, request: AgentRequest, files: list[UUID]) -> list[Evidence]:
        """File-level citations for earlier turns' files, checked against the current catalog again."""
        if not files:
            return []
        try:
            return list(self._file_snapshots(request, files).citations)
        except SyncAccessDenied:
            return []

    def _file_snapshots(self, request: AgentRequest, files: list[UUID]) -> ToolResult:
        snapshots = LibraryService(self.session).catalog_file_snapshots(
            scope=request.scope, user_id=request.user_id, providers=request.providers, node_ids=files,
        )
        return ToolResult(
            "summarize_inventory",
            {
                "semantics": "persisted_inventory_references_with_extractive_content",
                "items": [
                    {
                        "id": str(snapshot.id), "kind": "file", "name": snapshot.name,
                        "index_status": snapshot.index_status, "excerpt": snapshot.excerpt,
                    }
                    for snapshot in snapshots
                ],
            },
            citations=_snapshot_citations(snapshots),
            file_chunks=tuple((str(snapshot.id), snapshot.chunks) for snapshot in snapshots),
            file_document_ids=tuple((str(snapshot.id), snapshot.document_id) for snapshot in snapshots
                                    if snapshot.document_id is not None),
        )

    def _honest_insufficient(
        self, result: QuestionResult | None, request: AgentRequest, targets: list[tuple[str, UUID]],
    ) -> QuestionResult:
        """Replace answer=None with an honest message that still carries the consulted files as Fontes."""
        status = result.retrieval_status if result is not None else RETRIEVAL_STATUS_BELOW_THRESHOLD
        citations = _document_citations([
            *(result.citations if result is not None else []),
            *self._reauthorized_citations(request, [node_id for kind, node_id in targets if kind == "file"]),
        ])
        if status == RETRIEVAL_STATUS_NO_INDEXED_CONTENT:
            text = (
                "Ainda não há conteúdo indexado consultável para esta pergunta. Aguarde a sincronização "
                "ou escolha outra pasta ou arquivo."
            )
        elif status == RETRIEVAL_STATUS_NO_COMPATIBLE_EMBEDDINGS:
            text = (
                "O conteúdo foi encontrado, mas a indexação de IA ainda não terminou. Tente novamente em "
                "alguns instantes."
            )
        else:
            text = (
                "Não encontrei, nos trechos indexados, evidência suficiente para responder a isso com "
                "segurança. Os documentos consultados não permitem confirmar esse detalhe. "
                "Você pode esclarecer a pessoa, empresa ou período a que se refere, ou selecionar "
                "uma fonte com @ para continuar a consulta."
            )
        if citations:
            text += "\n\nArquivos consultados:\n" + "\n".join(
                f"- {sanitize_label(item.document_name)} (fonte {index})" for index, item in enumerate(citations, 1)
            )
        return QuestionResult(
            answer=text,
            confidence="insufficient_evidence",
            citations=citations,
            retrieval_status=status,
            coverage=result.coverage if result is not None else None,
            resolved_context=result.resolved_context if result is not None else None,
        )

    def _complete_inventory(
        self, request: AgentRequest, *, mentions: list[tuple[str, UUID]], parent_id: UUID, deadline: float,
        include_excerpts: bool = False,
    ) -> ToolResult:
        items: list[dict[str, object]] = []
        citations: list[Evidence] = []
        file_chunks: list[tuple[str, tuple[str, ...]]] = []
        page = 1
        total = 0
        while len(items) < INVENTORY_MAX_ITEMS:
            _require_time(deadline)
            result = self.tools.list_library_children(
                scope=request.scope, user_id=request.user_id, providers=request.providers, mentions=mentions,
                parent_id=parent_id, page=page, page_size=INVENTORY_PAGE_SIZE,
                include_excerpts=include_excerpts,
            )
            page_items = result.payload["items"]
            assert isinstance(page_items, list)
            items.extend(page_items)
            citations.extend(result.citations)
            file_chunks.extend(result.file_chunks)
            total = result.payload["total"]
            assert isinstance(total, int)
            if len(page_items) < INVENTORY_PAGE_SIZE or len(items) >= total:
                break
            page += 1
        returned = min(len(items), INVENTORY_MAX_ITEMS)
        return ToolResult(
            "list_library_children",
            {
                "semantics": "direct_children_local_catalog_snapshot",
                "items": items[:returned],
                "page": 1,
                "page_size": INVENTORY_PAGE_SIZE,
                "total": total,
                "returned": returned,
                "truncated": total > returned,
                "inventory_folder_id": str(parent_id),
            },
            citations=tuple(citations),
            file_chunks=tuple(file_chunks),
        )


@dataclass
class AgentRun:
    """State of one request through the stages, and how it becomes the agent's return value."""

    decision: IntentDecision
    intent: str
    targets: list[tuple[str, UUID]]
    conversation: ConversationState
    results: list[ToolResult] = field(default_factory=list)
    answer: QuestionResult | None = None
    conversation_citations: list[Evidence] = field(default_factory=list)
    fallback: str | None = None
    # Listed files still authorized but without indexed content, left out of this answer.
    unindexed_listed: int = 0

    def folders(self) -> list[UUID]:
        return [node_id for kind, node_id in self.targets if kind == "folder"]

    def files(self) -> list[UUID]:
        return [node_id for kind, node_id in self.targets if kind == "file"]

    def add(self, result: ToolResult) -> None:
        self.results.append(result)

    def finish(
        self, result: QuestionResult,
    ) -> tuple[QuestionResult, list[dict[str, object]], list[dict[str, str]]]:
        serialized = [{"name": item.name, "result": item.payload} for item in self.results]
        context = dict(result.resolved_context or {})
        context.update({
            "intent": self.intent, "decided_by": self.decision.decided_by,
            "target": self.decision.target, "tools": [item.name for item in self.results],
        })
        if self.decision.standalone_query:
            context["standalone_query"] = self.decision.standalone_query
        if self.fallback:
            context["fallback"] = self.fallback
        return replace(result, resolved_context=context), serialized, _catalog_references(serialized)


def _require_time(deadline: float) -> None:
    if time.monotonic() >= deadline:
        log_agent_phase(
            logger, phase="tool_execution", started_at=time.monotonic(), deadline=deadline,
            failure_kind="agent_deadline",
        )
        raise AIProviderUnavailable("document agent deadline exceeded")


def _with_unindexed_notice(result: QuestionResult, count: int) -> QuestionResult:
    """Say that listed files were left out for lack of indexed content; count only, no names."""
    if not count or not result.answer or result.retrieval_status == RETRIEVAL_STATUS_NO_INDEXED_CONTENT:
        return result
    notice = (
        f"Observação: {count} arquivo da lista anterior ficou sem conteúdo indexado e não foi "
        "considerado nesta resposta." if count == 1 else
        f"Observação: {count} arquivos da lista anterior ficaram sem conteúdo indexado e não foram "
        "considerados nesta resposta."
    )
    return replace(result, answer=f"{result.answer}\n\n{notice}")


def _document_citations(evidence: Iterable[Evidence]) -> list[Evidence]:
    """One citation per document, in first-use order, preferring an entry that has a link."""
    chosen: dict[UUID, Evidence] = {}
    for item in evidence:
        current = chosen.get(item.document_id)
        if current is None or (not current.source_url.strip() and item.source_url.strip()):
            chosen[item.document_id] = item
    return list(chosen.values())


def _evidence_payload(item: Evidence) -> dict[str, object]:
    return {
        "document_id": str(item.document_id), "document_name": item.document_name,
        "excerpt": item.excerpt, "page_number": item.page_number, "source_provider": item.source_provider,
    }


def _json_size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode())


def _synthesis_sources(results: list[ToolResult]) -> list[Evidence]:
    sources: list[Evidence] = []
    seen: set[UUID] = set()
    for result in results:
        evidence = [*result.citations, *(result.question_result.citations if result.question_result else [])]
        for item in evidence:
            if item.chunk_id in seen or not item.excerpt.strip():
                continue
            seen.add(item.chunk_id)
            sources.append(item)
    return sources[:MAX_SYNTHESIS_SOURCES]


def _evidence_draft(sources: list[Evidence]) -> str:
    """Excerpts of the current sources with their [n] markers: a base that cites nothing else."""
    return "\n".join(f"{item.excerpt.strip()} [{index}]" for index, item in enumerate(sources, 1))


def _synthesis_catalog(results: list[ToolResult]) -> list[dict[str, object]]:
    # Names and index state only: ids and URLs never reach the model.
    catalog: list[dict[str, object]] = []
    for result in results:
        items = result.payload.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                catalog.append({
                    key: item[key] for key in ("name", "kind", "index_status", "modified_at") if key in item
                })
    return catalog[:MAX_SYNTHESIS_CATALOG_ITEMS]


def _catalog_references(results: list[dict[str, object]]) -> list[dict[str, str]]:
    for result in reversed(results):
        payload = result.get("result")
        if not isinstance(payload, dict):
            continue
        items = payload.get("items")
        if not isinstance(items, list):
            continue
        references: list[dict[str, str]] = []
        for item in items:
            if not (
                isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and isinstance(item.get("kind"), str)
                and isinstance(item.get("name"), str)
            ):
                continue
            reference = {"id": item["id"], "kind": item["kind"], "name": item["name"]}
            inventory_folder_id = payload.get("inventory_folder_id")
            if item["kind"] == "file" and isinstance(inventory_folder_id, str):
                reference["folder_id"] = inventory_folder_id
            elif item["kind"] == "file" and isinstance(item.get("folder_id"), str):
                reference["folder_id"] = item["folder_id"]
            references.append(reference)
        return references
    return []


def _catalog_question_result(result: ToolResult, summaries: dict[str, str] | None = None) -> QuestionResult:
    items = result.payload.get("items", [])
    if not isinstance(items, list):
        items = []
    summaries = summaries or {}
    rows = [
        _catalog_item_row(item, summaries.get(str(item.get("id"))))
        for item in items
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    ]
    if result.name == "summarize_inventory":
        answer = "Conteúdo por arquivo do inventário autorizado:\n" + "\n".join(rows)
        return QuestionResult(
            answer=answer, confidence="supported", citations=list(result.citations), retrieval_status="catalog",
            resolved_context={"catalog_tool": result.name},
        )
    if result.payload.get("semantics") == "direct_children_local_catalog_snapshot":
        prefix = (
            "Arquivos no catálogo autorizado "
            "(instantâneo local; não é uma listagem ao vivo do provedor):"
        )
    else:
        prefix = "Itens encontrados no catálogo autorizado:"
    if result.payload.get("semantics") == "authorized_local_file_inventory":
        prefix = f"{result.payload['total']} arquivos no catálogo local autorizado (instantâneo local):"
    suffix = (
        f"\n\nMostrando os primeiros {result.payload['returned']} de {result.payload['total']} "
        "itens; refine a pasta para continuar."
        if result.payload.get("truncated") else ""
    )
    answer = "Nenhum item encontrado no catálogo autorizado." if not rows else prefix + "\n" + "\n".join(rows) + suffix
    return QuestionResult(
        answer=answer, confidence="supported", citations=list(result.citations), retrieval_status="catalog",
        resolved_context={"catalog_tool": result.name, **({
            "inventory_total": result.payload["total"],
            "inventory_returned": result.payload["returned"],
            "inventory_truncated": result.payload["truncated"],
            "inventory_scope": (
                "direct_folder_files" if result.payload.get("inventory_folder_id") else "catalog_selection"
            ),
        } if "returned" in result.payload else {})},
    )


def _snapshot_citations(snapshots: Iterable[CatalogFileSnapshot]) -> tuple[Evidence, ...]:
    return tuple(
        Evidence(
            document_id=snapshot.document_id,
            document_name=snapshot.name,
            # Catalog snapshots are file-level; the document id stands in for a chunk.
            chunk_id=snapshot.document_id,
            excerpt=snapshot.excerpt or "",
            page_number=None,
            source_url=snapshot.source_url or "",
            score=1.0,
            source_provider=snapshot.source_provider,
        )
        for snapshot in snapshots
        if snapshot.document_id is not None
    )


_SENTENCE_END = re.compile(r"[.!?…][\"')\]»”]*(?=\s|$)")


def _sentence_preview(text: str, target: int) -> str:
    """Leading indexed text ended at a sentence near the target; never cut inside a word."""
    flat = " ".join(text.split())
    if len(flat) <= target:
        return flat
    ends = [match.end() for match in _SENTENCE_END.finditer(flat)]
    within = [end for end in ends if end <= target]
    if within and within[-1] >= target // 3:
        return flat[:within[-1]]
    beyond = [end for end in ends if target < end <= target * 2]
    if beyond:
        return flat[:beyond[0]]
    if within:
        return flat[:within[-1]]
    return flat[:target].rsplit(" ", 1)[0].rstrip(" ,;:-|") + "…"


def _extractive_row(text: str, target: int) -> str:
    return f"Síntese extrativa do conteúdo indexado: {_sentence_preview(text, target)}"


def _complete_summary(text: str, target: int) -> str:
    """A model summary as one line ending in a full sentence; empty when it cannot be one."""
    flat = " ".join(text.split())
    if not flat:
        return ""
    ends = [match.end() for match in _SENTENCE_END.finditer(flat)]
    if not ends:
        return ""
    if ends[-1] != len(flat):
        flat = flat[:ends[-1]]
    # The target is an instruction; only a runaway answer is brought back to sentence bounds.
    return _sentence_preview(flat, target * 2) if len(flat) > target * 3 else flat


_NO_INDEXED_TEXT = "não há conteúdo indexado suficiente para resumir este arquivo."


def _catalog_item_row(item: dict[str, object], summary: str | None = None) -> str:
    name = item["name"]
    if summary:
        return f"- {name}: {summary}"
    if isinstance(item.get("excerpt"), str) and item["excerpt"].strip():
        return f"- {name}: {_extractive_row(item['excerpt'], FileSummaries().target_chars)}"
    if item.get("index_status") == "not_indexed":
        return f"- {name}: sem conteúdo indexado disponível."
    if "excerpt" in item:
        return f"- {name}: {_NO_INDEXED_TEXT}"
    return f"- {name} ({'Arquivo' if item.get('kind') == 'file' else 'Pasta'})"


def agent_service_from_settings(session: Session, provider: SemanticProvider, settings) -> AgentService:
    """Build the same bounded agent for browser and programmatic requests."""
    return AgentService(
        session=session, provider=provider,
        limits=AgentLimits(max_result_bytes=settings.agent_max_tool_result_bytes,
                           max_seconds=settings.agent_max_seconds),
        models=FlowModels(planner_model=settings.agent_planner_model,
                          synthesis_model=settings.agent_synthesis_model,
                          intent_timeout_seconds=settings.agent_intent_timeout_seconds),
        file_summaries=FileSummaries(target_chars=settings.agent_file_summary_chars,
                                    model=settings.agent_file_summary_model,
                                    timeout_seconds=settings.agent_file_summary_timeout_seconds),
    )
