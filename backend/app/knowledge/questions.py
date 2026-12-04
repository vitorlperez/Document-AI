"""Scoped semantic retrieval and cited-answer orchestration."""

import random
import re
import time
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Protocol
from uuid import UUID

import httpx  # noqa: F401  (patch target: tests patch app.knowledge.questions.httpx.post)
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session, defer

from app.audit_usage.service import UsageService
from app.core.logging import current_request_id
from app.core.scoping import OrganizationScope
from app.core.sqlids import ids_clause
from app.integrations.models import DataSource
from app.knowledge.evidence import (  # noqa: F401  (moved; re-exported for external importers)
    _EVIDENCE_MARKER,
    _EVIDENCE_MARKER_GROUP,
    _FACT_REQUEST_TERMS,
    _GENERIC_QUERY_TERMS,
    _INVENTORY_DOCUMENT_TERMS,
    _INVENTORY_REQUEST_TERMS,
    _QUERY_STOPWORDS,
    _QUERY_TOKEN,
    _SUMMARY_REQUEST_TERMS,
    MAX_EVIDENCE_CONTEXT_CHARS,
    MAX_SUMMARY_CHUNKS_PER_DOCUMENT,
    MAX_SUMMARY_CONTEXT_CHARS,
    MIN_STRONG_LEXICAL_TERM_LENGTH,
    Evidence,
    GeneratedAnswer,
    QuestionResult,
    _all_document_inventory_evidence,
    _consolidate_content_citations,
    _cosine_similarity,
    _cross_document_pool,
    _document_inventory_fallback,
    _document_summary_evidence,
    _equivalent_passages,
    _evaluate_summary_claims,
    _evidence,
    _evidence_context_chars,
    _expand_evidence_neighbors,
    _fallback_sentence,
    _has_distinctive_exact_term,
    _hybrid_score,
    _insufficient_evidence,
    _is_document_inventory_question,
    _is_document_inventory_summary_question,
    _is_selection_summary_question,
    _join_overlapping_text,
    _lexical_score,
    _merge_contiguous_evidence,
    _number_answer_sources,
    _query_terms,
    _select_diverse_evidence,
    _source_key,
    _summary_passage_score,
    _valid_summary_claims,
    _validate_citations,
)
from app.knowledge.models import Document, DocumentChunk
from app.knowledge.openai_provider import (  # noqa: F401  (moved; re-exported for external importers)
    _REQUEST_DEADLINE,
    ANSWER_FORMAT_GUIDANCE,
    ANSWER_MODEL,
    ANSWER_OUTPUT_SCHEMA,
    CONTENT_ANSWER_FORMAT_GUIDANCE,
    CONTENT_SYNTHESIS_GUIDANCE,
    EMBED_MAX_BACKOFF_SECONDS,
    EMBEDDING_MODEL,
    FILE_SUMMARY_SCHEMA,
    INTENT_GUIDANCE,
    PLANNER_MODEL,
    AIProviderAuthError,
    AIProviderRateLimited,
    AIProviderUnavailable,
    OpenAIQuestionProvider,
    _deterministic_options,
    _response_output_text,
    _retry_after_seconds,
    file_summary_instructions,
    logger,
    request_deadline,
)
from app.knowledge.queryability import folder_is_queryable
from app.knowledge.similarity import PgVectorSimilarity, SimilarityIndex, default_similarity
from app.knowledge.untrusted import (  # noqa: F401  (surface kept)
    UNTRUSTED_NOTICE,
    fence_sources,
    strip_invisible,
)
from app.library.tool_groups import tool_group
from app.spaces.access import SpaceAccessResolver
from app.spaces.filter import narrowed_to_spaces
from app.spaces.readable import readable_document_clause
from app.workspaces.models import WorkspaceFolder

MIN_EVIDENCE_SCORE = 0.45
EMBED_BATCH_SIZE = 16
MAX_EMBED_WORKERS = 3
EMBED_RATE_LIMIT_RETRIES = 4
EMBED_BACKOFF_SECONDS = 2.0
MAX_LEXICAL_CANDIDATES = 100
MAX_SEMANTIC_CANDIDATES = 100
RETRIEVAL_STATUS_SUFFICIENT = "sufficient_evidence"
RETRIEVAL_STATUS_NO_INDEXED_CONTENT = "no_indexed_content"
RETRIEVAL_STATUS_NO_COMPATIBLE_EMBEDDINGS = "no_compatible_embeddings"
RETRIEVAL_STATUS_BELOW_THRESHOLD = "below_evidence_threshold"
RETRIEVAL_STATUS_INVALID_GENERATION = "invalid_generation_output"


class SemanticProvider(Protocol):
    def embed(self, *, texts: list[str]) -> list[list[float]]: ...
    def answer(self, *, question: str, evidence: list["Evidence"]) -> "GeneratedAnswer": ...
    def summarize_documents(self, *, question: str, evidence: list["Evidence"]) -> list[dict]: ...
    def assess_summary(self, *, claims: list[dict], evidence: list["Evidence"]) -> list[dict]: ...


class EmbeddingService:
    """Create vectors only for chunks already isolated to one workspace."""

    def __init__(self, session: Session, provider: SemanticProvider):
        self.session = session
        self.provider = provider

    def embed_workspace(self, *, scope: OrganizationScope, workspace_folder_id: UUID,
                        external_file_ids: list[str] | None = None) -> int:
        chunks = list(
            self.session.scalars(
                select(DocumentChunk)
                .join(Document, Document.id == DocumentChunk.document_id)
                .where(
                    Document.organization_id == scope.organization_id,
                    Document.workspace_folder_id == workspace_folder_id,
                    Document.index_status == "indexed",
                    *([Document.external_file_id.in_(external_file_ids)] if external_file_ids is not None else []),
                    DocumentChunk.organization_id == scope.organization_id,
                    DocumentChunk.workspace_folder_id == workspace_folder_id,
                    or_(
                        DocumentChunk.embedding.is_(None),
                        DocumentChunk.embedding_model.is_(None),
                        DocumentChunk.embedding_model != EMBEDDING_MODEL,
                    ),
                )
                .order_by(DocumentChunk.document_id, DocumentChunk.position)
            )
        )
        self.embed_chunks(chunks)
        return len(chunks)

    def embed_chunks(self, chunks: list[DocumentChunk]) -> None:
        batches = [
            chunks[start : start + EMBED_BATCH_SIZE]
            for start in range(0, len(chunks), EMBED_BATCH_SIZE)
        ]
        inputs: list[list[str]] = []
        for batch in batches:
            texts = [_embedding_input(chunk) for chunk in batch]
            UsageService(self.session).check_and_record(
                scope=OrganizationScope(batch[0].organization_id),
                metric="embedding_tokens",
                increment=sum(_estimated_tokens(text) for text in texts),
            )
            inputs.append(texts)
        # Network calls overlap, while all ORM objects and usage accounting stay
        # on the worker thread. A failed batch leaves the transaction uncommitted.
        with ThreadPoolExecutor(max_workers=min(MAX_EMBED_WORKERS, len(inputs) or 1)) as executor:
            vectors_by_batch = list(executor.map(self._embed_batch, inputs))
        for batch, vectors in zip(batches, vectors_by_batch, strict=True):
            if len(vectors) != len(batch):
                raise AIProviderUnavailable("AI provider returned invalid embeddings")
            for chunk, vector in zip(batch, vectors, strict=True):
                chunk.embedding = vector
                chunk.embedding_vec = vector
                chunk.embedding_model = EMBEDDING_MODEL
        self.session.flush()

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        for attempt in range(EMBED_RATE_LIMIT_RETRIES + 1):
            try:
                return self.provider.embed(texts=texts)
            except AIProviderRateLimited as error:
                if attempt == EMBED_RATE_LIMIT_RETRIES:
                    raise
                delay = error.retry_after_seconds
                if delay is None:
                    delay = min(EMBED_MAX_BACKOFF_SECONDS, EMBED_BACKOFF_SECONDS * (2**attempt))
                    delay += random.uniform(0, 1)
                logger.warning(
                    "embedding request rate limited",
                    extra={
                        "event": "ingestion_embedding",
                        "result": "rate_limited",
                        "action": "retry",
                        "attempt": attempt + 1,
                        "delay_seconds": round(delay, 2),
                    },
                )
                time.sleep(delay)
        raise AssertionError("rate-limit retry loop must return or raise")  # pragma: no cover


class QuestionService:
    def __init__(
        self, session: Session, provider: SemanticProvider,
        similarity: SimilarityIndex | None = None,
    ):
        self.session = session
        self.provider = provider
        self.similarity = similarity
        self.evidence_context_chars = getattr(
            provider, "evidence_context_chars", MAX_EVIDENCE_CONTEXT_CHARS
        )

    def ask_selection(
        self,
        *,
        scope: OrganizationScope,
        user_id: UUID,
        question: str,
        providers: list[str],
        mentions: list[tuple[str, UUID]],
        answer_mode: str | None = None,
        retrieval_question: str | None = None,
        space_ids: Collection[UUID] | None = None,
    ) -> QuestionResult:
        with narrowed_to_spaces(space_ids):
            return self._ask_selection(
                scope=scope, user_id=user_id, question=question, providers=providers, mentions=mentions,
                answer_mode=answer_mode, retrieval_question=retrieval_question,
            )

    def _ask_selection(
        self,
        *,
        scope: OrganizationScope,
        user_id: UUID,
        question: str,
        providers: list[str],
        mentions: list[tuple[str, UUID]],
        answer_mode: str | None = None,
        retrieval_question: str | None = None,
    ) -> QuestionResult:
        from app.ingestion.service import SyncAccessDenied
        from app.integrations.google_drive import GoogleAccessDenied
        from app.library.service import LibraryService

        try:
            selection = LibraryService(self.session).resolve_question_selection(
                scope=scope, user_id=user_id, providers=providers, mentions=mentions
            )
        except SyncAccessDenied as error:
            raise GoogleAccessDenied("question scope access denied") from error
        if selection.all_folder_ids:
            result = self.ask(
                scope=scope,
                user_id=user_id,
                workspace_folder_ids=selection.all_folder_ids,
                allow_partial_scopes=bool(selection.partial_folder_ids),
                document_ids=selection.document_ids,
                question=question,
                answer_mode=answer_mode,
                retrieval_question=retrieval_question,
                read_selected_documents=bool(mentions) and all(kind == "file" for kind, _ in mentions),
            )
        else:
            result = self._no_indexed_content(scope)
        return replace(
            result,
            coverage=selection.coverage,
            resolved_context={
                "providers": providers,
                "folder_count": len(selection.all_folder_ids),
                "document_count": len(selection.document_ids)
                if selection.document_ids is not None
                else None,
                "mention_node_ids": [str(node_id) for node_id in selection.accepted_node_ids],
            },
        )

    def ask_scope(
        self,
        *,
        scope: OrganizationScope,
        user_id: UUID,
        question: str,
        question_scope: str,
        provider: str | None = None,
        space_ids: Collection[UUID] | None = None,
    ) -> QuestionResult:
        """Resolve the authorized index at the service boundary, never live tool data."""
        with narrowed_to_spaces(space_ids):
            return self._ask_scope(
                scope=scope, user_id=user_id, question=question, question_scope=question_scope, provider=provider
            )

    def _ask_scope(
        self,
        *,
        scope: OrganizationScope,
        user_id: UUID,
        question: str,
        question_scope: str,
        provider: str | None = None,
    ) -> QuestionResult:
        # Local import avoids the library's embedding-model dependency cycle.
        from app.ingestion.service import SyncAccessDenied
        from app.integrations.google_drive import GoogleAccessDenied
        from app.library.service import LibraryService

        if question_scope not in {"provider", "organization"}:
            raise ValueError("scope must be provider or organization")
        if (question_scope == "provider" and not provider) or (
            question_scope == "organization" and provider is not None
        ):
            raise ValueError("provider is required only for provider scope")
        if provider is not None and not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", provider):
            raise ValueError("provider is invalid")
        normalized_question = _normalized_question(question)
        try:
            contexts = LibraryService(self.session).question_contexts(
                scope=scope, user_id=user_id, include_partial=True)
        except SyncAccessDenied as error:
            raise GoogleAccessDenied("question scope access denied") from error
        requested_provider = tool_group(provider)
        selected = [
            item
            for item in contexts
            if question_scope == "organization"
            or tool_group(item.source_provider) == requested_provider
        ]
        from app.library.service import question_coverage
        coverage = question_coverage(selected)
        # Keep explicit no-embedding status when a synchronized scope has content.
        folders = [item for item in selected if folder_is_queryable(item, self.session)]
        if not folders:
            result = self._no_indexed_content(scope)
        else:
            result = self.ask(
                scope=scope,
                user_id=user_id,
                workspace_folder_ids=[item.id for item in folders],
                allow_partial_scopes=any(item.partial for item in folders),
                question=normalized_question,
            )
        return replace(result, coverage=coverage)

    def ask(self, *, scope: OrganizationScope, user_id: UUID, **kwargs) -> QuestionResult:
        """Answer from folders the caller may read; every citation carries the caller's Spaces (ADR-0021 E2)."""
        from app.knowledge.space_seals import seal_citations

        resolved: list = []  # the single access resolution of this question, reused for the seals
        result = self._ask(scope=scope, user_id=user_id, resolved_access=resolved, **kwargs)
        return seal_citations(self.session, resolved[0], result) if resolved else result

    def _ask(
        self,
        *,
        scope: OrganizationScope,
        user_id: UUID,
        workspace_folder_id: UUID | None = None,
        workspace_folder_ids: list[UUID] | None = None,
        document_ids: set[UUID] | None = None,
        question: str,
        answer_mode: str | None = None,
        read_selected_documents: bool | None = None,
        retrieval_question: str | None = None,
        resolved_access: list | None = None,
        allow_partial_scopes: bool = False,
    ) -> QuestionResult:
        """answer_mode "summary" or "relevance" is a decision already made by the
        agent's intent classifier; None keeps the keyword rules. "evidence" returns
        the per-document summary passages as citations without any model call, for
        the agent to synthesize from. "content" ranks candidates without a score
        rejection: the grounded answer model decides whether they support the fact."""
        if answer_mode not in {None, "summary", "relevance", "evidence", "content"}:
            raise ValueError("unknown answer mode")
        started_at = time.perf_counter()
        normalized_question = _normalized_question(question)
        # What retrieval searches for, when it differs from what the answer model is asked
        # (a follow-up joined with the conversation); the answer always gets the question.
        retrieval_text = " ".join((retrieval_question or "").split()) or normalized_question
        if len(retrieval_text) > 1000:
            raise ValueError("retrieval question must contain at most 1000 characters")
        if workspace_folder_ids is not None and workspace_folder_id is not None:
            raise ValueError("select one folder scope representation")
        folder_ids = list(
            dict.fromkeys(
                workspace_folder_ids
                if workspace_folder_ids is not None
                else ([workspace_folder_id] if workspace_folder_id else [])
            )
        )
        if not folder_ids:
            raise ValueError("at least one workspace folder is required")
        if document_ids is not None and not document_ids:
            raise ValueError("at least one indexed document is required")
        # One access resolution per question (spike M2): the same SpaceAccess authorizes every
        # folder and feeds the coverage contexts, instead of one membership query per folder.
        from app.ingestion.service import SyncAccessDenied
        from app.integrations.google_drive import GoogleAccessDenied
        from app.library.service import LibraryService, question_coverage
        resolver = SpaceAccessResolver(self.session)
        try:
            access = resolver.resolve(scope=scope, user_id=user_id)
            if resolved_access is not None:
                resolved_access.append(access)
            authorized_folders = resolver.require_folders(
                scope=scope, user_id=user_id, workspace_folder_ids=folder_ids, access=access,
                allow_partial=allow_partial_scopes
            )
        except SyncAccessDenied as error:
            raise GoogleAccessDenied("workspace access denied") from error
        for folder in authorized_folders:
            if not folder_is_queryable(folder, self.session):
                raise ValueError("workspace folder is not ready")
        coverage = question_coverage([
            context for context in LibraryService(self.session).question_contexts(
                scope=scope, user_id=user_id, access=access, include_partial=True
            )
            if context.id in folder_ids
        ])
        sync_coverage = coverage if coverage["partial"] else None
        source_metadata = {
            folder_id: (source_id, provider)
            for folder_id, source_id, provider in self.session.execute(
                select(WorkspaceFolder.id, DataSource.id, DataSource.provider)
                .join(DataSource, DataSource.id == WorkspaceFolder.source_id)
                .where(
                    WorkspaceFolder.id.in_(folder_ids),
                    WorkspaceFolder.organization_id == scope.organization_id,
                    DataSource.organization_id == scope.organization_id,
                )
            ).all()
        }
        if len(source_metadata) != len(folder_ids):
            raise GoogleAccessDenied("question source access denied")
        source_providers = {
            folder_id: metadata[1] for folder_id, metadata in source_metadata.items()
        }
        UsageService(self.session).check_and_record(scope=scope, metric="questions", increment=1)
        base_filters = [
            Document.organization_id == scope.organization_id,
            ids_clause(self.session, Document.workspace_folder_id, folder_ids),
            readable_document_clause(self.session, access),
            Document.index_status == "indexed",
            *([ids_clause(self.session, Document.id, document_ids)] if document_ids is not None else []),
            DocumentChunk.organization_id == scope.organization_id,
            ids_clause(self.session, DocumentChunk.workspace_folder_id, folder_ids),
            DocumentChunk.workspace_folder_id == Document.workspace_folder_id,
        ]
        indexed_chunk_count = int(
            self.session.scalar(
                select(func.count(DocumentChunk.id))
                .join(Document, Document.id == DocumentChunk.document_id)
                .where(*base_filters)
            )
            or 0
        )
        if indexed_chunk_count == 0:
            return self._complete(
                _insufficient_evidence(RETRIEVAL_STATUS_NO_INDEXED_CONTENT),
                started_at=started_at,
                coverage=sync_coverage,
                indexed_chunk_count=0,
            )
        scoped_filters = [
            *base_filters,
            DocumentChunk.embedding.is_not(None),
            DocumentChunk.embedding_model == EMBEDDING_MODEL,
        ]
        similarity = self.similarity or default_similarity(self.session)
        # With pgvector the vectors stay in the database: scores come back as (id, float).
        vector_options = (
            [defer(DocumentChunk.embedding), defer(DocumentChunk.embedding_vec)]
            if isinstance(similarity, PgVectorSimilarity) else []
        )
        wants_summary = (
            answer_mode in {"summary", "evidence"}
            if answer_mode is not None
            else _is_document_inventory_summary_question(normalized_question)
            or (document_ids is not None and _is_selection_summary_question(normalized_question))
        )
        explicitly_selected = (
            document_ids is not None if read_selected_documents is None else read_selected_documents
        )
        inventory_question = answer_mode is None and _is_document_inventory_question(normalized_question)
        # Summaries, inventories and explicit file selections enumerate documents and need every chunk of
        # their scope. A plain semantic question does not: the database returns only the top-K (spike M1).
        top_k_only = not (wants_summary or inventory_question or explicitly_selected)
        canonical_document_ids: set[UUID] = set()
        if top_k_only:
            canonical_document_ids = self._canonical_document_ids(scoped_filters, source_metadata)
            scoped_filters = [*scoped_filters, ids_clause(self.session, Document.id, canonical_document_ids)]
            scoped_rows: list[tuple[Document, DocumentChunk]] = []
            compatible_count = int(
                self.session.scalar(
                    select(func.count(DocumentChunk.id))
                    .join(Document, Document.id == DocumentChunk.document_id)
                    .where(*scoped_filters)
                )
                or 0
            )
            if compatible_count == 0:
                return self._complete(
                    _insufficient_evidence(RETRIEVAL_STATUS_NO_COMPATIBLE_EMBEDDINGS),
                    started_at=started_at,
                    coverage=sync_coverage,
                    indexed_chunk_count=indexed_chunk_count,
                )
        else:
            scoped_rows = list(
                self.session.execute(
                    select(Document, DocumentChunk)
                    .join(DocumentChunk, DocumentChunk.document_id == Document.id)
                    .where(*scoped_filters)
                    .options(*vector_options)
                ).all()
            )
            if not scoped_rows:
                return self._complete(
                    _insufficient_evidence(RETRIEVAL_STATUS_NO_COMPATIBLE_EMBEDDINGS),
                    started_at=started_at,
                    coverage=sync_coverage,
                    indexed_chunk_count=indexed_chunk_count,
                )
            scoped_rows = _deduplicate_indexed_copies(scoped_rows, source_metadata)
            compatible_count = len(scoped_rows)
        if wants_summary:
            return self._summary_answer(
                answer_mode=answer_mode,
                scoped_rows=scoped_rows,
                source_providers=source_providers,
                normalized_question=normalized_question,
                started_at=started_at,
                sync_coverage=sync_coverage,
                indexed_chunk_count=indexed_chunk_count,
                compatible_count=compatible_count,
            )
        if inventory_question:
            return self._inventory_answer(
                scoped_rows=scoped_rows,
                source_providers=source_providers,
                started_at=started_at,
                sync_coverage=sync_coverage,
                indexed_chunk_count=indexed_chunk_count,
                compatible_count=compatible_count,
            )
        UsageService(self.session).check_and_record(
            scope=scope, metric="embedding_tokens", increment=_estimated_tokens(retrieval_text)
        )
        question_embedding = self.provider.embed(texts=[retrieval_text])[0]
        (
            similarities, semantic_candidates, lexical_candidates, ranked_candidates, query_terms
        ) = self._ranked_candidates(
            similarity=similarity,
            question_embedding=question_embedding,
            retrieval_text=retrieval_text,
            scoped_filters=scoped_filters,
            scoped_rows=scoped_rows,
            top_k_only=top_k_only,
            vector_options=vector_options,
        )
        return self._grounded_answer(
            answer_mode=answer_mode,
            explicitly_selected=explicitly_selected,
            top_k_only=top_k_only,
            scoped_rows=scoped_rows,
            scoped_filters=scoped_filters,
            vector_options=vector_options,
            similarity=similarity,
            similarities=similarities,
            question_embedding=question_embedding,
            retrieval_text=retrieval_text,
            normalized_question=normalized_question,
            source_providers=source_providers,
            query_terms=query_terms,
            ranked_candidates=ranked_candidates,
            semantic_candidates=semantic_candidates,
            lexical_candidates=lexical_candidates,
            started_at=started_at,
            sync_coverage=sync_coverage,
            indexed_chunk_count=indexed_chunk_count,
            compatible_count=compatible_count,
        )

    def _summary_answer(
        self,
        *,
        answer_mode: str | None,
        scoped_rows: list[tuple[Document, DocumentChunk]],
        source_providers: dict[UUID, str],
        normalized_question: str,
        started_at: float,
        sync_coverage: dict | None,
        indexed_chunk_count: int,
        compatible_count: int,
    ) -> QuestionResult:
        """Per-document evaluated summary (or, for answer_mode "evidence", the summary passages as citations)."""
        inventory_evidence = _all_document_inventory_evidence(scoped_rows, source_providers)
        summary_evidence = _document_summary_evidence(
            scoped_rows, source_providers, normalized_question
        )
        if answer_mode == "evidence":
            return self._complete(
                QuestionResult(
                    answer=None,
                    confidence="supported" if summary_evidence else "insufficient_evidence",
                    citations=summary_evidence,
                    retrieval_status=RETRIEVAL_STATUS_SUFFICIENT
                    if summary_evidence
                    else RETRIEVAL_STATUS_BELOW_THRESHOLD,
                ),
                started_at=started_at,
                coverage=sync_coverage,
                indexed_chunk_count=indexed_chunk_count,
                compatible_embedding_count=compatible_count,
                selected_candidate_count=len(summary_evidence),
                retrieval_strategy="document_evidence",
            )
        claims: list[dict] = []
        assessments: list[dict] = []
        provider_outcome = "summary_partial"
        if summary_evidence:
            try:
                claims = self.provider.summarize_documents(
                    question=normalized_question, evidence=summary_evidence
                )
                candidates = _valid_summary_claims(claims, summary_evidence)
                assessments = (
                    self.provider.assess_summary(claims=candidates, evidence=summary_evidence)
                    if candidates
                    else []
                )
                claims = candidates
            except AIProviderUnavailable:
                provider_outcome = "summary_provider_unavailable"
        accepted, fallback = _evaluate_summary_claims(claims, assessments, summary_evidence)
        cited_indexes = {index for _text, indexes in accepted + fallback for index in indexes}
        cited_evidence = list(inventory_evidence)
        for index in sorted(cited_indexes):
            item = summary_evidence[index - 1]
            if item.chunk_id not in {existing.chunk_id for existing in cited_evidence}:
                cited_evidence.append(item)
        inventory = _document_inventory_fallback(inventory_evidence)
        inventory_text = _number_answer_sources(
            inventory.text,
            inventory.citation_indexes,
            inventory_evidence,
            cited_evidence,
            document_identity=True,
        )
        ordinals = {item.document_id: index for index, item in enumerate(inventory_evidence, 1)}
        synthesized_ids = {
            summary_evidence[indexes[0] - 1].document_id for _text, indexes in accepted
        }
        covered_document_ids = synthesized_ids | {
            summary_evidence[indexes[0] - 1].document_id for _text, indexes in fallback
        }
        sections = [
            f"Arquivos encontrados no conteúdo indexado ({len(inventory_evidence)}):\n\n{inventory_text}"
        ]
        summary_lines: dict[UUID, list[str]] = {}
        for text_value, indexes in accepted:
            document_id = summary_evidence[indexes[0] - 1].document_id
            summary_lines.setdefault(document_id, []).append(
                f"- {text_value} (fonte {ordinals[document_id]})"
            )
        for text_value, indexes in fallback:
            document_id = summary_evidence[indexes[0] - 1].document_id
            summary_lines.setdefault(document_id, []).append(
                f"- Trecho literal (síntese sem suporte nesta afirmação): “{text_value}” "
                f"(fonte {ordinals[document_id]})"
            )
        for item in inventory_evidence:
            lines = summary_lines.get(item.document_id)
            if lines:
                sections.append(
                    f"{item.document_name} (fonte {ordinals[item.document_id]}):\n"
                    + "\n".join(lines)
                )
        missing = [
            item for item in inventory_evidence if item.document_id not in covered_document_ids
        ]
        if missing:
            missing_indexes = [inventory_evidence.index(item) + 1 for item in missing]
            missing_text = _number_answer_sources(
                "\n".join(
                    f"- {item.document_name} [{index}]"
                    for item, index in zip(missing, missing_indexes, strict=True)
                ),
                missing_indexes,
                inventory_evidence,
                cited_evidence,
                document_identity=True,
            )
            sections.append(
                "Sem informação substantiva verificável nesta resposta (arquivo no inventário):\n\n"
                + missing_text
            )
        selected_counts: dict[UUID, int] = {}
        total_counts: dict[UUID, int] = {}
        for document, _chunk in scoped_rows:
            total_counts[document.id] = total_counts.get(document.id, 0) + 1
        for item in summary_evidence:
            selected_counts[item.document_id] = (
                selected_counts.get(item.document_id, 0) + len(item.chunk_ids or (item.chunk_id,))
            )
        sections.append(
            f"Cobertura da síntese avaliada: {len(synthesized_ids)} de {len(inventory_evidence)} "
            f"arquivos; {len(covered_document_ids) - len(synthesized_ids)} com recuo extrativo. "
            "Passagens consultadas por arquivo: "
            + "; ".join(
                f"{item.document_name} (fonte {ordinals[item.document_id]}): "
                f"{selected_counts.get(item.document_id, 0)}/{total_counts[item.document_id]} chunks"
                for item in inventory_evidence
            )
            + ". A avaliação reduz erros, mas não garante ausência de afirmações incorretas."
        )
        if len(synthesized_ids) == len(inventory_evidence) and not fallback:
            provider_outcome = "summary_complete"
        return self._complete(
            QuestionResult(
                answer="\n\n".join(sections),
                confidence="supported",
                citations=cited_evidence,
                retrieval_status=RETRIEVAL_STATUS_SUFFICIENT,
            ),
            started_at=started_at,
            coverage=sync_coverage,
            indexed_chunk_count=indexed_chunk_count,
            compatible_embedding_count=compatible_count,
            selected_candidate_count=len(summary_evidence),
            provider_outcome=provider_outcome,
            retrieval_strategy="document_inventory_evaluated_summary",
        )

    def _inventory_answer(
        self,
        *,
        scoped_rows: list[tuple[Document, DocumentChunk]],
        source_providers: dict[UUID, str],
        started_at: float,
        sync_coverage: dict | None,
        indexed_chunk_count: int,
        compatible_count: int,
    ) -> QuestionResult:
        """Metadata-only sample of the indexed files; no model call."""
        inventory_evidence = _document_inventory_evidence(scoped_rows, source_providers)
        generated = _document_inventory_fallback(inventory_evidence)
        cited_evidence = inventory_evidence
        return self._complete(
            QuestionResult(
                answer=f"Arquivos encontrados no conteúdo indexado (amostra, não um inventário completo):\n\n{_number_answer_sources(generated.text, generated.citation_indexes, inventory_evidence, cited_evidence, document_identity=True)}",
                confidence="supported",
                citations=cited_evidence,
                retrieval_status=RETRIEVAL_STATUS_SUFFICIENT,
            ),
            started_at=started_at,
            coverage=sync_coverage,
            indexed_chunk_count=indexed_chunk_count,
            compatible_embedding_count=compatible_count,
            selected_candidate_count=len(inventory_evidence),
            provider_outcome="metadata_inventory",
            retrieval_strategy="document_inventory",
        )

    def _ranked_candidates(
        self,
        *,
        similarity,
        question_embedding: list[float],
        retrieval_text: str,
        scoped_filters: list,
        scoped_rows: list[tuple[Document, DocumentChunk]],
        top_k_only: bool,
        vector_options: list,
    ) -> tuple[dict, list, list, list, set[str]]:
        """Semantic + lexical candidates ranked by hybrid score.

        Returns (similarities, semantic_candidates, lexical_candidates, ranked_candidates,
        query_terms); `similarities` is later extended in place by the neighbor expansion.
        """
        if top_k_only:
            similarities = similarity.top(
                self.session, filters=scoped_filters, question_embedding=question_embedding,
                limit=MAX_SEMANTIC_CANDIDATES,
            )
            semantic_candidates = sorted(
                self._hydrate_chunks(list(similarities), vector_options),
                key=lambda row: (-similarities.get(row[1].id, 0.0), str(row[1].id)),
            )[:MAX_SEMANTIC_CANDIDATES]
        else:
            similarities = similarity.scores(
                self.session, filters=scoped_filters,
                question_embedding=question_embedding, rows=scoped_rows,
            )
            semantic_candidates = sorted(
                scoped_rows,
                key=lambda row: (
                    -similarities.get(row[1].id, 0.0),
                    str(row[1].id),
                ),
            )[:MAX_SEMANTIC_CANDIDATES]
        query_terms = _query_terms(retrieval_text)
        lexical_candidates = (
            list(
                self.session.execute(
                    select(Document, DocumentChunk)
                    .join(DocumentChunk, DocumentChunk.document_id == Document.id)
                    .where(
                        *scoped_filters,
                        *([] if top_k_only else [ids_clause(
                            self.session, Document.id, {document.id for document, _chunk in scoped_rows}
                        )]),
                        or_(
                            *(DocumentChunk.search_text.ilike(f"%{term}%") for term in query_terms)
                        ),
                    )
                    .options(*vector_options)
                    .order_by(DocumentChunk.id)
                    .limit(MAX_LEXICAL_CANDIDATES)
                ).all()
            )
            if query_terms
            else []
        )
        if top_k_only:
            # Lexical hits outside the semantic top-K still need their real similarity for ranking.
            self._add_missing_similarities(
                similarities, lexical_candidates, similarity, scoped_filters, question_embedding
            )
        rows_by_chunk_id = {chunk.id: (document, chunk) for document, chunk in semantic_candidates}
        rows_by_chunk_id.update(
            {chunk.id: (document, chunk) for document, chunk in lexical_candidates}
        )
        ranked_candidates = sorted(
            (
                (
                    document,
                    chunk,
                    _hybrid_score(
                        retrieval_text, document, chunk, similarities.get(chunk.id, 0.0)
                    ),
                    _lexical_score(document, chunk, query_terms),
                )
                for document, chunk in rows_by_chunk_id.values()
            ),
            key=lambda item: (
                not _has_distinctive_exact_term(item[0], item[1], query_terms),
                -item[2],
                item[0].name,
                str(item[1].id),
            ),
        )
        return similarities, semantic_candidates, lexical_candidates, ranked_candidates, query_terms

    def _grounded_answer(
        self,
        *,
        answer_mode: str | None,
        explicitly_selected: bool,
        top_k_only: bool,
        scoped_rows: list[tuple[Document, DocumentChunk]],
        scoped_filters: list,
        vector_options: list,
        similarity,
        similarities: dict,
        question_embedding: list[float],
        retrieval_text: str,
        normalized_question: str,
        source_providers: dict[UUID, str],
        query_terms: set[str],
        ranked_candidates: list,
        semantic_candidates: list,
        lexical_candidates: list,
        started_at: float,
        sync_coverage: dict | None,
        indexed_chunk_count: int,
        compatible_count: int,
    ) -> QuestionResult:
        """Evidence selection from the ranked candidates, then the grounded answer model."""
        supported = [
            _evidence(document, chunk, score, source_providers.get(document.workspace_folder_id))
            for document, chunk, score, lexical_score in ranked_candidates
            # An explicit file selection grounds the search in its own indexed content.
            # Semantic scores should rank passages, not prevent reading the chosen source.
            if explicitly_selected
            or answer_mode == "content"
            or score >= MIN_EVIDENCE_SCORE
            or _has_distinctive_exact_term(document, chunk, query_terms)
        ]
        if explicitly_selected:
            # Include positions outside the candidate top-k for explicitly chosen files;
            # the total context budget, rather than an arbitrary count, bounds this read.
            candidate_ids = {item.chunk_id for item in supported}
            supported.extend(
                _evidence(
                    document, chunk,
                    _hybrid_score(
                        retrieval_text, document, chunk, similarities.get(chunk.id, 0.0)
                    ),
                    source_providers.get(document.workspace_folder_id),
                )
                for document, chunk in scoped_rows if chunk.id not in candidate_ids
            )
        else:
            expansion_rows = scoped_rows
            if top_k_only:
                expansion_rows = self._neighbor_rows(supported, scoped_filters, vector_options)
                self._add_missing_similarities(
                    similarities, expansion_rows, similarity, scoped_filters, question_embedding
                )
            supported = _expand_evidence_neighbors(
                supported, expansion_rows, source_providers, retrieval_text, similarities
            )
        supported = _select_diverse_evidence(supported, max_chars=self.evidence_context_chars)
        top_score = ranked_candidates[0][2] if ranked_candidates else None
        if not supported:
            return self._complete(
                _insufficient_evidence(RETRIEVAL_STATUS_BELOW_THRESHOLD),
                started_at=started_at,
                coverage=sync_coverage,
                indexed_chunk_count=indexed_chunk_count,
                compatible_embedding_count=compatible_count,
                semantic_candidate_count=len(semantic_candidates),
                lexical_candidate_count=len(lexical_candidates),
                top_score=top_score,
            )
        try:
            generated = self.provider.answer(question=normalized_question, evidence=supported)
        except AIProviderUnavailable:
            # Retrieval has already selected authorized evidence. A slow final model
            # must not erase those sources or turn a partially completed answer into 503.
            # Source links remain available, but a timeout is not a factual synthesis.
            # Never turn a full evidence budget into an unsolicited document dump.
            consulted_by_document: dict[UUID, Evidence] = {}
            for item in supported:
                existing = consulted_by_document.get(item.document_id)
                if existing is None or (not existing.source_url and item.source_url):
                    consulted_by_document[item.document_id] = item
            consulted = list(consulted_by_document.values())
            return self._complete(
                QuestionResult(
                    answer=(
                        "A síntese automática ficou indisponível. Tente novamente; "
                        "as fontes consultadas estão disponíveis abaixo."
                    ),
                    confidence="supported",
                    citations=consulted,
                    retrieval_status=RETRIEVAL_STATUS_SUFFICIENT,
                ),
                started_at=started_at,
                coverage=sync_coverage,
                indexed_chunk_count=indexed_chunk_count,
                compatible_embedding_count=compatible_count,
                semantic_candidate_count=len(semantic_candidates),
                lexical_candidate_count=len(lexical_candidates),
                selected_candidate_count=len(supported),
                top_score=top_score,
                provider_outcome="provider_unavailable_extractive_fallback",
            )
        cited_evidence = _validate_citations(generated.citation_indexes, supported)
        if (
            not generated.text
            or generated.text.lower() == "insufficient evidence."
            or not cited_evidence
        ):
            return self._complete(
                # A grounded abstention still consulted these authorized sources.
                # Preserve them so the agent can return an honest answer with links.
                replace(_insufficient_evidence(RETRIEVAL_STATUS_INVALID_GENERATION), citations=supported),
                started_at=started_at,
                coverage=sync_coverage,
                indexed_chunk_count=indexed_chunk_count,
                compatible_embedding_count=compatible_count,
                semantic_candidate_count=len(semantic_candidates),
                lexical_candidate_count=len(lexical_candidates),
                selected_candidate_count=len(supported),
                top_score=top_score,
                provider_outcome="invalid_output",
            )
        return self._complete(
            QuestionResult(
                answer=_number_answer_sources(
                    generated.text, generated.citation_indexes, supported, cited_evidence
                ),
                confidence="supported",
                citations=cited_evidence,
                retrieval_status=RETRIEVAL_STATUS_SUFFICIENT,
            ),
            started_at=started_at,
            coverage=sync_coverage,
            indexed_chunk_count=indexed_chunk_count,
            compatible_embedding_count=compatible_count,
            semantic_candidate_count=len(semantic_candidates),
            lexical_candidate_count=len(lexical_candidates),
            selected_candidate_count=len(supported),
            top_score=top_score,
            provider_outcome="accepted",
        )

    def _canonical_document_ids(self, scoped_filters, source_metadata) -> set[UUID]:
        """Newest indexed copy per source file, from document columns only (no chunks, no entities)."""
        rows = self.session.execute(
            select(
                Document.id, Document.workspace_folder_id, Document.external_file_id,
                Document.modified_at, Document.indexed_at,
            )
            .where(exists().where(DocumentChunk.document_id == Document.id, *scoped_filters))
        ).all()
        canonical: dict[tuple[UUID, str], object] = {}
        for row in rows:
            key = (source_metadata[row.workspace_folder_id][0], row.external_file_id)
            previous = canonical.get(key)
            if previous is None or _document_recency(row) > _document_recency(previous):
                canonical[key] = row
        return {row.id for row in canonical.values()}

    def _hydrate_chunks(self, chunk_ids: list[UUID], vector_options) -> list[tuple[Document, DocumentChunk]]:
        if not chunk_ids:
            return []
        return list(self.session.execute(
            select(Document, DocumentChunk)
            .join(DocumentChunk, DocumentChunk.document_id == Document.id)
            .where(ids_clause(self.session, DocumentChunk.id, chunk_ids))
            .options(*vector_options)
        ).all())

    def _neighbor_rows(self, evidence: list[Evidence], scoped_filters, vector_options) -> list[tuple[Document, DocumentChunk]]:
        """Only the chunks one position away from each document's strongest supported seed."""
        anchors: dict[UUID, Evidence] = {}
        for item in evidence:
            if item.document_id not in anchors or item.score > anchors[item.document_id].score:
                anchors[item.document_id] = item
        windows = [
            and_(Document.id == document_id, DocumentChunk.position.in_([anchor.chunk_positions[0] - 1, anchor.chunk_positions[0] + 1]))
            for document_id, anchor in anchors.items() if anchor.chunk_positions
        ]
        if not windows:
            return []
        return list(self.session.execute(
            select(Document, DocumentChunk)
            .join(DocumentChunk, DocumentChunk.document_id == Document.id)
            .where(*scoped_filters, or_(*windows))
            .options(*vector_options)
        ).all())

    def _add_missing_similarities(self, similarities, rows, similarity, scoped_filters, question_embedding) -> None:
        missing = [(document, chunk) for document, chunk in rows if chunk.id not in similarities]
        if not missing:
            return
        similarities.update(similarity.scores(
            self.session,
            filters=[*scoped_filters, ids_clause(self.session, DocumentChunk.id, [chunk.id for _d, chunk in missing])],
            question_embedding=question_embedding, rows=missing,
        ))

    def _no_indexed_content(self, scope: OrganizationScope) -> QuestionResult:
        UsageService(self.session).check_and_record(
            scope=scope, metric="questions", increment=1
        )
        return self._complete(
            _insufficient_evidence(RETRIEVAL_STATUS_NO_INDEXED_CONTENT),
            started_at=time.perf_counter(),
            indexed_chunk_count=0,
        )

    def _complete(
        self,
        result: QuestionResult,
        *,
        started_at: float,
        indexed_chunk_count: int,
        coverage: dict[str, int | bool] | None = None,
        compatible_embedding_count: int = 0,
        semantic_candidate_count: int = 0,
        lexical_candidate_count: int = 0,
        selected_candidate_count: int = 0,
        top_score: float | None = None,
        provider_outcome: str = "not_called",
        retrieval_strategy: str = "hybrid",
    ) -> QuestionResult:
        logger.info(
            "semantic question complete",
            extra={
                "event": "semantic_question",
                "request_id": current_request_id(),
                "result": result.confidence,
                "retrieval_status": result.retrieval_status,
                "provider_outcome": provider_outcome,
                "retrieval_strategy": retrieval_strategy,
                "indexed_chunk_count": indexed_chunk_count,
                "compatible_embedding_count": compatible_embedding_count,
                "semantic_candidate_count": semantic_candidate_count,
                "lexical_candidate_count": lexical_candidate_count,
                "selected_candidate_count": selected_candidate_count,
                "top_score_bucket": _score_bucket(top_score),
                "elapsed_ms": round((time.perf_counter() - started_at) * 1000, 2),
            },
        )
        return replace(result, coverage=coverage) if coverage is not None else result


def _deduplicate_indexed_copies(
    rows: list[tuple[Document, DocumentChunk]],
    source_metadata: dict[UUID, tuple[UUID, str]],
) -> list[tuple[Document, DocumentChunk]]:
    """Keep the newest indexed copy of a source file shared by overlapping folders.

    Provider-local external IDs are qualified by source connection, so equal IDs
    in different tools/accounts remain independent evidence.
    """
    canonical: dict[tuple[UUID, str], Document] = {}
    for document, _chunk in rows:
        key = (source_metadata[document.workspace_folder_id][0], document.external_file_id)
        previous = canonical.get(key)
        if previous is None or _document_recency(document) > _document_recency(previous):
            canonical[key] = document
    ids = {document.id for document in canonical.values()}
    return [(document, chunk) for document, chunk in rows if document.id in ids]


def _document_recency(document: Document) -> tuple[str, str, str]:
    return (
        document.modified_at.isoformat() if document.modified_at else "",
        document.indexed_at.isoformat() if document.indexed_at else "",
        str(document.id),
    )


def _embedding_input(chunk: DocumentChunk) -> str:
    """Use document/section context for vectors while keeping citations verbatim."""
    context = chunk.search_text
    return context if context.strip() else chunk.text


def _document_inventory_evidence(
    rows: list[tuple[Document, DocumentChunk]], source_providers: dict[UUID, str]
) -> list[Evidence]:
    return _select_diverse_evidence(
        _all_document_inventory_evidence(rows, source_providers),
        max_chars=MAX_EVIDENCE_CONTEXT_CHARS,
    )


def _score_bucket(score: float | None) -> str:
    if score is None:
        return "none"
    if score < 0.2:
        return "below_0_2"
    if score < 0.4:
        return "0_2_to_0_39"
    if score < 0.6:
        return "0_4_to_0_59"
    return "0_6_or_higher"


def _normalized_question(question: str) -> str:
    normalized = " ".join(question.split())
    if not normalized or len(normalized) > 1000:
        raise ValueError("question must contain between 1 and 1000 characters")
    return normalized


def _estimated_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


# Public retrieval primitives shared by API/MCP.
query_terms = _query_terms
join_overlapping_text = _join_overlapping_text
