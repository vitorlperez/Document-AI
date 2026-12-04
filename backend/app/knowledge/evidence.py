"""Evidence model, packing and citation helpers for scoped cited answers."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from math import sqrt
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from app.knowledge.models import Document, DocumentChunk
from app.knowledge.presentation import strip_answer_links, strip_block_label
from app.knowledge.untrusted import strip_invisible

# About 16k estimated tokens, leaving ample room for instructions and output.
# Runtime EVIDENCE_CONTEXT_CHARS can tune this for the deployed model.
MAX_EVIDENCE_CONTEXT_CHARS = 64000
MAX_SUMMARY_CHUNKS_PER_DOCUMENT = 8
MAX_SUMMARY_CONTEXT_CHARS = 24000
MIN_STRONG_LEXICAL_TERM_LENGTH = 5
_FACT_REQUEST_TERMS = frozenset(
    {
        "quando",
        "when",
        "onde",
        "where",
        "quem",
        "who",
        "quanto",
        "quanta",
        "quantos",
        "quantas",
        "how",
        "much",
        "many",
        "custa",
        "custo",
        "valor",
        "data",
        "idade",
        "nascimento",
        "birth",
        "date",
        "birthday",
        "year",
        "age",
        "ano",
        "aniversario",
        "aniversário",
        "nasceu",
        "prazo",
        "deadline",
        "preço",
        "preco",
        "percentual",
        "porcentagem",
    }
)
_INVENTORY_DOCUMENT_TERMS = frozenset(
    {"arquivo", "arquivos", "documento", "documentos", "file", "files", "document", "documents"}
)
_INVENTORY_REQUEST_TERMS = frozenset(
    {
        "qual",
        "quais",
        "lista",
        "listar",
        "liste",
        "list",
        "existem",
        "existe",
        "tem",
        "há",
        "ha",
        "mostrar",
        "mostre",
        "show",
    }
)
_SUMMARY_REQUEST_TERMS = frozenset(
    {
        "principal",
        "principais",
        "resuma",
        "resumir",
        "resumo",
        "resumos",
        "sintese",
        "síntese",
        "sintetize",
        "sintetizar",
        "highlights",
        "overview",
        "summaries",
        "summary",
    }
)
_GENERIC_QUERY_TERMS = frozenset(
    {
        "conteudo",
        "conteúdo",
        "dado",
        "dados",
        "detalhe",
        "detalhes",
        "informacao",
        "informação",
        "informacoes",
        "informações",
        "sobre",
        "temos",
        "tenho",
    }
)
_QUERY_TOKEN = re.compile(r"[^\W_]+", flags=re.UNICODE)
_QUERY_STOPWORDS = frozenset(
    {
        "a",
        "ao",
        "aos",
        "as",
        "com",
        "como",
        "da",
        "das",
        "de",
        "do",
        "dos",
        "e",
        "em",
        "essa",
        "esse",
        "esta",
        "estas",
        "este",
        "estes",
        "foi",
        "na",
        "nas",
        "no",
        "nos",
        "o",
        "os",
        "ou",
        "para",
        "por",
        "qual",
        "quais",
        "que",
        "quando",
        "se",
        "sem",
        "sobre",
        "um",
        "uma",
        "what",
        "when",
        "where",
        "which",
        "with",
        "and",
        "are",
        "does",
        "for",
        "from",
        "how",
        "is",
        "the",
        "was",
        "were",
    }
)
_EVIDENCE_MARKER_GROUP = re.compile(r"\[\d+\](?:\s*[,;]?\s*\[\d+\])*")
_EVIDENCE_MARKER = re.compile(r"\[(\d+)\]")


@dataclass(frozen=True)
class Evidence:
    document_id: UUID
    document_name: str
    chunk_id: UUID
    excerpt: str
    page_number: int | None
    source_url: str
    score: float
    source_provider: str | None = None
    # Original provenance survives merging; chunk_id/page_number anchor the passage.
    chunk_ids: tuple[UUID, ...] = ()
    chunk_positions: tuple[int, ...] = ()
    # The caller's Spaces that grant this file (SpaceRef tuples), filled by the service after retrieval.
    spaces: tuple = ()


@dataclass(frozen=True)
class QuestionResult:
    answer: str | None
    confidence: str
    citations: list[Evidence]
    retrieval_status: str
    coverage: dict[str, int | bool] | None = None
    resolved_context: dict[str, object] | None = None

    def __post_init__(self) -> None:
        if self.answer is not None:
            object.__setattr__(self, "answer", strip_block_label(strip_answer_links(self.answer)[0]))


@dataclass(frozen=True)
class GeneratedAnswer:
    text: str
    citation_indexes: list[int]

    def __post_init__(self) -> None:
        object.__setattr__(self, "text", strip_block_label(strip_answer_links(self.text)[0]))


def _evidence(
    document: Document, chunk: DocumentChunk, score: float, source_provider: str | None = None
) -> Evidence:
    return Evidence(
        document_id=document.id,
        document_name=document.name,
        chunk_id=chunk.id,
        excerpt=chunk.text,
        page_number=chunk.page_number,
        source_url=document.source_url,
        score=score,
        source_provider=source_provider,
        chunk_ids=(chunk.id,),
        chunk_positions=(chunk.position,),
    )


def _expand_evidence_neighbors(
    evidence: list[Evidence], rows: list[tuple[Document, DocumentChunk]],
    source_providers: dict[UUID, str], question: str, similarities: Mapping[UUID, float],
) -> list[Evidence]:
    """One-hop window around each document's strongest supported seed, within scope.

    Neighbors may contain a heading or continuation that scores poorly by itself.
    They never become new seeds; an unrelated document cannot enter through expansion.
    """
    anchors: dict[UUID, Evidence] = {}
    for item in evidence:
        if item.document_id not in anchors or item.score > anchors[item.document_id].score:
            anchors[item.document_id] = item
    selected_ids = {item.chunk_id for item in evidence}
    expanded = list(evidence)
    for document, chunk in rows:
        anchor = anchors.get(document.id)
        if (
            anchor and anchor.chunk_positions and chunk.id not in selected_ids
            and abs(chunk.position - anchor.chunk_positions[0]) == 1
        ):
            expanded.append(_evidence(
                document, chunk,
                _hybrid_score(question, document, chunk, similarities.get(chunk.id, 0.0)),
                source_providers.get(document.workspace_folder_id),
            ))
    return expanded


def _join_overlapping_text(left: str, right: str) -> str:
    """Remove only literal redundancy, never shared topic vocabulary."""
    if right in left:
        return left
    if left in right:
        return right
    # Chunkers can repeat a suffix/prefix with different whitespace. Match complete
    # tokens (at least three) and keep the original text of all unique content.
    left_words = list(re.finditer(r"\S+", left))
    right_words = list(re.finditer(r"\S+", right))
    if right_words:
        # Prefix function finds the longest literal overlap in linear time, even
        # for long/repetitive passages; None cannot occur as a source token.
        tokens = ([m.group() for m in right_words] + [None]
                  + [m.group() for m in left_words[-len(right_words):]])
        prefix = [0] * len(tokens)
        for index in range(1, len(tokens)):
            size = prefix[index - 1]
            while size and tokens[index] != tokens[size]:
                size = prefix[size - 1]
            if tokens[index] == tokens[size]:
                size += 1
            prefix[index] = size
        overlap = prefix[-1]
        if overlap >= 3:
            return left.rstrip() + right[right_words[overlap - 1].end():]
    return left + "\n" + right


def _merge_contiguous_evidence(evidence: list[Evidence]) -> list[Evidence]:
    documents: dict[UUID, list[Evidence]] = {}
    for item in evidence:
        documents.setdefault(item.document_id, []).append(item)
    merged: list[Evidence] = []
    for items in documents.values():
        ordered = sorted(items, key=lambda item: (
            item.chunk_positions[0] if item.chunk_positions else 0, str(item.chunk_id)
        ))
        passages: list[Evidence] = []
        for item in ordered:
            adjacent = bool(passages and passages[-1].chunk_positions and item.chunk_positions
                            and passages[-1].chunk_positions[-1] + 1 == item.chunk_positions[0])
            if not adjacent:
                redundant = next((i for i, prior in enumerate(passages)
                                  if item.excerpt in prior.excerpt), None)
                if redundant is not None:
                    prior = passages[redundant]
                    # A duplicate across a gap does not establish continuity across it.
                    passages[redundant] = replace(
                        prior, chunk_ids=prior.chunk_ids + item.chunk_ids,
                        score=max(prior.score, item.score),
                    )
                    continue
                passages.append(item)
                continue
            prior = passages[-1]
            passages[-1] = replace(
                prior, excerpt=_join_overlapping_text(prior.excerpt, item.excerpt),
                score=max(prior.score, item.score),
                chunk_ids=prior.chunk_ids + item.chunk_ids,
                chunk_positions=prior.chunk_positions + item.chunk_positions,
            )
        merged.extend(passages)
    return merged


def _select_diverse_evidence(
    evidence: list[Evidence], *, max_chars: int | None = None
) -> list[Evidence]:
    """Pack whole passages by relevance, then present them in original document order."""
    budget = MAX_EVIDENCE_CONTEXT_CHARS if max_chars is None else max_chars
    selected: list[Evidence] = []
    # Merging never crosses documents, so the merged size is a per-document sum: a candidate
    # re-merges only its own document's passages instead of everything selected so far.
    by_document: dict[UUID, list[Evidence]] = {}
    document_chars: dict[UUID, int] = {}
    total = 0
    # Stable ties preserve the caller's inventory/document order.
    for item in sorted(evidence, key=lambda item: -item.score):
        same_document = [*by_document.get(item.document_id, []), item]
        merged_chars = sum(_evidence_context_chars(passage) for passage in _merge_contiguous_evidence(same_document))
        proposed_total = total - document_chars.get(item.document_id, 0) + merged_chars
        if proposed_total <= budget:
            selected.append(item)
            by_document[item.document_id] = same_document
            document_chars[item.document_id] = merged_chars
            total = proposed_total
    # Keep the retrieval's exact-entity/document priority for presentation, while
    # the packing decision above prioritizes score within the shared budget.
    document_order = {item.document_id: index for index, item in reversed(list(enumerate(evidence)))}
    selected.sort(key=lambda item: document_order[item.document_id])
    return _merge_contiguous_evidence(selected)


def _evidence_context_chars(item: Evidence) -> int:
    # Mirrors the source wrapper sent to the answer provider, allowing room
    # for a longer source index without tying the budget to a document count.
    wrapper = (
        f"[Source 9999999999: {item.document_name}; tool: {item.source_provider or 'unknown'}; "
        "selected excerpt]\n"
    )
    return len(wrapper) + len(item.excerpt) + 2


def _cosine_similarity(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return 0.0
    denominator = sqrt(sum(value * value for value in left)) * sqrt(
        sum(value * value for value in right)
    )
    return (
        sum(a * b for a, b in zip(left, right, strict=True)) / denominator if denominator else 0.0
    )


def _hybrid_score(
    question: str, document: Document, chunk: DocumentChunk, semantic_score: float
) -> float:
    query_terms = _query_terms(question)
    lexical_score = _lexical_score(document, chunk, query_terms)
    return (0.8 * semantic_score) + (0.2 * lexical_score)


def _lexical_score(document: Document, chunk: DocumentChunk, query_terms: set[str]) -> float:
    searchable_terms = set(_QUERY_TOKEN.findall(f"{document.name} {chunk.search_text}".casefold()))
    return (
        sum(term in searchable_terms for term in query_terms) / len(query_terms)
        if query_terms
        else 0.0
    )


def _has_distinctive_exact_term(
    document: Document, chunk: DocumentChunk, query_terms: set[str]
) -> bool:
    # An exact entity/name match can rescue a broad lookup ("do we have info
    # about X?"), but should not by itself prove a requested fact ("when was
    # X born?"). Fact-seeking questions still need semantic evidence.
    if query_terms & _FACT_REQUEST_TERMS:
        return False
    searchable_terms = set(_QUERY_TOKEN.findall(f"{document.name} {chunk.search_text}".casefold()))
    return any(
        term in searchable_terms
        and term not in _GENERIC_QUERY_TERMS
        and len(term) >= MIN_STRONG_LEXICAL_TERM_LENGTH
        for term in query_terms
    )


def _is_document_inventory_question(question: str) -> bool:
    terms = {token.casefold() for token in _QUERY_TOKEN.findall(question)}
    # An explicit topical marker means the user wants relevant documents, not
    # an alphabetic inventory. This guard must run before generic scope words
    # such as "acesso" and "consultas" are removed below.
    if terms & {"sobre", "acerca", "mencionam", "menciona", "contêm", "contem", "referentes"}:
        return False
    return (
        bool(terms & _INVENTORY_DOCUMENT_TERMS)
        and bool(terms & _INVENTORY_REQUEST_TERMS)
    )


def _is_document_inventory_summary_question(question: str) -> bool:
    terms = {token.casefold() for token in _QUERY_TOKEN.findall(question)}
    return bool(
        terms & _INVENTORY_DOCUMENT_TERMS
        and terms & _INVENTORY_REQUEST_TERMS
        and terms & _SUMMARY_REQUEST_TERMS
    )


def _is_selection_summary_question(question: str) -> bool:
    """True when a question over explicitly mentioned files asks to summarize them.

    "Estruture melhor o resumo do arquivo" names no topic, so its embedding
    rarely clears MIN_EVIDENCE_SCORE; the mention already fixed which documents
    to read, so the per-document summary path applies instead of relevance.
    """
    terms = {token.casefold() for token in _QUERY_TOKEN.findall(question)}
    # "principal" alone is a fact lookup ("qual o principal cliente?"), not a summary.
    return bool(terms & (_SUMMARY_REQUEST_TERMS - {"principal", "principais"})) and not (
        terms & _FACT_REQUEST_TERMS
    )


def _all_document_inventory_evidence(
    rows: list[tuple[Document, DocumentChunk]], source_providers: dict[UUID, str]
) -> list[Evidence]:
    first_chunk_by_document: dict[UUID, tuple[Document, DocumentChunk]] = {}
    for document, chunk in rows:
        current = first_chunk_by_document.get(document.id)
        if current is None or (chunk.position, str(chunk.id)) < (
            current[1].position,
            str(current[1].id),
        ):
            first_chunk_by_document[document.id] = (document, chunk)
    return [
        _evidence(
            document,
            chunk,
            score=1.0,
            source_provider=source_providers.get(document.workspace_folder_id),
        )
        for document, chunk in sorted(
            first_chunk_by_document.values(),
            key=lambda item: (item[0].name.casefold(), str(item[0].id)),
        )
    ]


def _document_summary_evidence(
    rows: list[tuple[Document, DocumentChunk]], source_providers: dict[UUID, str], question: str
) -> list[Evidence]:
    """Rank substantive passages and spread the budget across document structure."""
    chunks_by_document: dict[UUID, tuple[Document, list[DocumentChunk]]] = {}
    for document, chunk in rows:
        entry = chunks_by_document.setdefault(document.id, (document, []))
        entry[1].append(chunk)
    ordered = sorted(
        chunks_by_document.values(), key=lambda item: (item[0].name.casefold(), str(item[0].id))
    )
    query_terms = (
        _query_terms(question)
        - _GENERIC_QUERY_TERMS
        - _SUMMARY_REQUEST_TERMS
        - _INVENTORY_DOCUMENT_TERMS
    )
    for _document, chunks in ordered:
        chunks.sort(key=lambda item: (item.position, str(item.id)))
        ranked = sorted(
            chunks,
            key=lambda item: (
                -_summary_passage_score(item, query_terms),
                item.position,
                str(item.id),
            ),
        )
        chosen: list[DocumentChunk] = []
        for item in ranked:
            if len(chosen) >= MAX_SUMMARY_CHUNKS_PER_DOCUMENT:
                break
            chosen.append(item)
        chunks[:] = chosen
    selected: list[Evidence] = []
    for chunk_index in range(max((len(chunks) for _document, chunks in ordered), default=0)):
        for document, chunks in ordered:
            if chunk_index >= len(chunks):
                continue
            evidence = _evidence(
                document,
                chunks[chunk_index],
                score=1.0,
                source_provider=source_providers.get(document.workspace_folder_id),
            )
            selected.append(evidence)
    return _select_diverse_evidence(selected, max_chars=MAX_SUMMARY_CONTEXT_CHARS)


def _summary_passage_score(chunk: DocumentChunk, query_terms: set[str]) -> float:
    text_value = chunk.text.strip()
    if not text_value:
        return -100.0
    words = _query_terms(text_value)
    lines = [line.strip() for line in text_value.splitlines() if line.strip()]
    structure = sum(line.startswith(("- ", "• ", "* ")) or line.endswith(":") for line in lines)
    substance = min(len(words), 100) / 25
    brevity_penalty = 3 if len(words) < 12 else 0
    relevance = 3 * len(words & query_terms)
    return relevance + substance + min(structure, 4) - brevity_penalty


def _valid_summary_claims(claims: list[dict], evidence: list[Evidence]) -> list[dict]:
    valid: list[dict] = []
    for claim in claims[:40]:
        if not isinstance(claim, dict):
            continue
        indexes = claim.get("passages")
        statement = claim.get("text")
        if (
            not isinstance(statement, str)
            or not statement.strip()
            or len(statement) > 500
            or not isinstance(indexes, list)
            or not indexes
            or any(
                type(index) is not int or index < 1 or index > len(evidence) for index in indexes
            )
        ):
            continue
        try:
            document_id = UUID(claim.get("document_id", ""))
        except (ValueError, TypeError, AttributeError):
            continue
        if all(
            evidence[index - 1].document_id == document_id and evidence[index - 1].excerpt.strip()
            for index in indexes
        ):
            valid.append(
                {
                    "document_id": str(document_id),
                    "text": statement.strip(),
                    "passages": list(dict.fromkeys(indexes)),
                }
            )
    return valid


def _fallback_sentence(evidence: Evidence) -> str:
    lines = [line.strip(" -•*\t") for line in evidence.excerpt.splitlines() if line.strip()]
    for line in lines:
        if len(_query_terms(line)) >= 7:
            match = re.search(r"[.!?](?:\s|$)", line)
            return line[: match.end()].strip() if match else line
    return ""


def _evaluate_summary_claims(
    claims: list[dict], assessments: list[dict], evidence: list[Evidence]
) -> tuple[list[tuple[str, list[int]]], list[tuple[str, list[int]]]]:
    verdicts = {}
    for item in assessments:
        if isinstance(item, dict) and type(item.get("claim_index")) is int:
            verdicts.setdefault(item["claim_index"], item.get("verdict"))
    accepted: list[tuple[str, list[int]]] = []
    fallback: list[tuple[str, list[int]]] = []
    for index, claim in enumerate(claims, 1):
        passages = claim["passages"]
        if verdicts.get(index) == "supported":
            accepted.append((claim["text"], passages))
        else:
            literal = _fallback_sentence(evidence[passages[0] - 1])
            if literal:
                fallback.append((literal, [passages[0]]))
    # A failed provider or an omitted document still gets a clearly labelled local excerpt.
    represented = {evidence[indexes[0] - 1].document_id for _text, indexes in accepted + fallback}
    for index, item in enumerate(evidence, 1):
        if item.document_id not in represented:
            literal = _fallback_sentence(item)
            if literal:
                fallback.append((literal, [index]))
                represented.add(item.document_id)
    return accepted, fallback


def _document_inventory_fallback(evidence: list[Evidence]) -> GeneratedAnswer:
    return GeneratedAnswer(
        text="\n".join(
            f"- {item.document_name} [{index}]" for index, item in enumerate(evidence, start=1)
        ),
        citation_indexes=list(range(1, len(evidence) + 1)),
    )


def _query_terms(text: str) -> set[str]:
    return {
        term
        for token in _QUERY_TOKEN.findall(text.casefold())
        if len(term := token.casefold()) > 1 and term not in _QUERY_STOPWORDS
    }


def _insufficient_evidence(retrieval_status: str) -> QuestionResult:
    return QuestionResult(
        answer=None,
        confidence="insufficient_evidence",
        citations=[],
        retrieval_status=retrieval_status,
    )


def _equivalent_passages(evidence: list[Evidence]) -> list[list[int]]:
    """Only identical nonempty passage content proves equivalence without an LLM.

    Names, scores and overlapping vocabulary cannot prove equivalence. Keep
    differing dates and complementary facts; semantic/translation equivalence
    is a claim-level choice made by the grounded synthesis model.
    """
    groups: dict[str, list[int]] = {}
    for index, item in enumerate(evidence, 1):
        content = " ".join(strip_invisible(item.excerpt).split())
        if content:
            groups.setdefault(content, []).append(index)
    return [indexes for indexes in groups.values() if len(indexes) > 1]


def _cross_document_pool(evidence: list[Evidence], source_text: str) -> str:
    # Group equivalent passages by content, never by filenames. Retain every
    # complete fenced passage and its original numeric provenance.
    return (
        "Cross-document evidence pool (source labels identify provenance, not answer sections).\n"
        + json.dumps({"equivalent_passages": _equivalent_passages(evidence)})
        + "\n\n" + source_text
    )


def _consolidate_content_citations(generated: GeneratedAnswer, evidence: list[Evidence]) -> GeneratedAnswer:
    # Repeating a legitimate source for several facts is harmless. Validate every
    # index before deduplicating so unknown indices still trigger the existing gate.
    if not generated.citation_indexes or any(
        type(index) is not int or not 1 <= index <= len(evidence)
        for index in generated.citation_indexes
    ):
        return generated
    generated = replace(generated, citation_indexes=list(dict.fromkeys(generated.citation_indexes)))
    aliases: dict[int, int] = {}
    cited = set(generated.citation_indexes)
    for group in _equivalent_passages(evidence):
        used = [index for index in generated.citation_indexes if index in group]
        if not used:
            continue
        canonical = next((index for index in used if evidence[index - 1].source_url), used[0])
        aliases.update({index: canonical for index in group if index in cited})

    def replace_group(match: re.Match[str]) -> str:
        indexes = dict.fromkeys(
            aliases.get(int(marker.group(1)), int(marker.group(1)))
            for marker in _EVIDENCE_MARKER.finditer(match.group())
        )
        return "".join(f"[{index}]" for index in indexes)

    return GeneratedAnswer(
        text=_EVIDENCE_MARKER_GROUP.sub(replace_group, generated.text),
        citation_indexes=list(dict.fromkeys(aliases.get(index, index) for index in generated.citation_indexes)),
    )


def _validate_citations(indexes: list[int], evidence: list[Evidence]) -> list[Evidence]:
    if (
        not indexes
        or not all(type(index) is int for index in indexes)
        or len(set(indexes)) != len(indexes)
        or any(index < 1 or index > len(evidence) for index in indexes)
    ):
        return []
    return [evidence[index - 1] for index in indexes]


def _source_key(item: Evidence) -> str:
    url = item.source_url.strip()
    if not url:
        return f"document:{item.document_id}"
    try:
        parts = urlsplit(url)
        path = parts.path.rstrip("/") if parts.path != "/" else parts.path
        return f"source:{urlunsplit((parts.scheme, parts.netloc, path, parts.query, ''))}"
    except ValueError:
        return f"source:{url}"


def _number_answer_sources(
    answer: str,
    cited_indexes: list[int],
    evidence: list[Evidence],
    cited_evidence: list[Evidence],
    *,
    document_identity: bool = False,
) -> str:
    """Translate selected evidence markers to the visible document-list ordinals."""
    identity = (lambda item: f"document:{item.document_id}") if document_identity else _source_key
    ordinals: dict[str, int] = {}
    for item in cited_evidence:
        ordinals.setdefault(identity(item), len(ordinals) + 1)
    index_to_ordinal = {index: ordinals[identity(evidence[index - 1])] for index in cited_indexes}

    def replace_group(match: re.Match[str]) -> str:
        numbers = list(
            dict.fromkeys(
                index_to_ordinal[int(marker.group(1))]
                for marker in _EVIDENCE_MARKER.finditer(match.group())
                if int(marker.group(1)) in index_to_ordinal
            )
        )
        if not numbers:
            return ""
        label = "fonte" if len(numbers) == 1 else "fontes"
        return f"({label} {' e '.join(map(str, numbers))})"

    numbered = _EVIDENCE_MARKER_GROUP.sub(replace_group, answer)
    return re.sub(r"[ \t]+([,.;:!?])", r"\1", numbered)
