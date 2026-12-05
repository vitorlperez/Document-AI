"""HybridRetriever on SQLite (PythonSimilarity): RRF formula, best-chunk-per-document, floor, fallbacks, quota."""
import logging

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import TimeoutError as SQLTimeoutError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.access.principal import Principal
from app.access.scope import ScopedAccess
from app.audit_usage.service import UsageLimitExceeded
from app.core.models import Base
from app.knowledge import hybrid
from app.knowledge.hybrid import RRF_K, HybridRetriever
from app.knowledge.models import Document, DocumentChunk
from app.knowledge.openai_provider import AIProviderUnavailable
from app.knowledge.questions import EMBEDDING_MODEL
from tests.access_helpers import seed_tenant


@pytest.fixture()
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


class Embedder:
    def __init__(self, vector=None, error=None):
        self.vector, self.error, self.calls = vector if vector is not None else [1.0, 0.0], error, []

    def embed(self, *, texts):
        self.calls.append(texts)
        if self.error:
            raise self.error
        return [self.vector]


class Meter:
    def __init__(self, error=None):
        self.error, self.charged = error, []

    def charge(self, *, scope, tokens):
        if self.error:
            raise self.error
        self.charged.append(tokens)


def _tenant(factory, name, text="x"):
    """Seed tenant whose own chunk is orthogonal to the query vector [1, 0] (never a semantic hit)."""
    tenant = seed_tenant(factory, name, text)
    with factory.begin() as session:
        for chunk in session.scalars(select(DocumentChunk).where(DocumentChunk.document_id == tenant.document_id)):
            chunk.embedding = [0.0, 1.0]
    return tenant


def _doc(session, tenant, key, text, embedding, *, extra_chunks=()):
    document = Document(
        organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id, external_file_id=key,
        name=key, mime_type="application/pdf", source_url=f"https://x.test/{key}", content_hash="b" * 64,
        processing_version="v1", index_status="indexed")
    session.add(document)
    session.flush()
    for position, (chunk_text, vector) in enumerate([(text, embedding), *extra_chunks]):
        session.add(DocumentChunk(
            organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id, document_id=document.id,
            position=position, text=chunk_text, search_text=chunk_text.lower(), embedding=vector,
            embedding_model=EMBEDDING_MODEL))
    return document.id


def _search(factory, tenant, retriever_args, query, **kwargs):
    with factory() as session:
        principal = Principal(tenant.organization_id, tenant.user_id, "api_key", frozenset())
        selection = ScopedAccess(session, principal).selection(None)
        return HybridRetriever(session, *retriever_args[:1], **retriever_args[1]).search(
            scope=principal.scope, user_id=tenant.user_id, query=query, selection=selection, **kwargs)


def test_rrf_fuses_both_sides_with_k60_and_max_per_document(factory):
    tenant = _tenant(factory, "A", "nada relevante")
    with factory.begin() as session:
        both = _doc(session, tenant, "both", "contrato de aluguel", [1.0, 0.0])
        lexical_only = _doc(session, tenant, "lex", "aluguel mensal", [0.0, 1.0])
        semantic_only = _doc(session, tenant, "sem", "locação residencial", [0.9, 0.1])
    hits = _search(factory, tenant, (Embedder(), {"meter": Meter()}), "aluguel")
    ids = [h.document_id for h in hits]
    assert ids[0] == both and set(ids) == {both, lexical_only, semantic_only}
    # lexical ties (SQLite rank=1) are ordered by name: both(1), lex(2); semantic: both(1), sem(2), seed doc is orthogonal
    assert hits[0].score == pytest.approx(1 / (RRF_K + 1) + 1 / (RRF_K + 1))
    assert {h.document_id: h.score for h in hits}[lexical_only] == pytest.approx(1 / (RRF_K + 2))


def test_document_score_is_best_chunk_not_the_sum(factory):
    tenant = _tenant(factory, "A", "x")
    with factory.begin() as session:
        many = _doc(session, tenant, "many", "aluguel um", [1.0, 0.0],  # distinct vectors: deterministic ranks
                    extra_chunks=[("aluguel dois", [0.9, 0.1]), ("aluguel tres", [0.8, 0.2])])
    (hit,) = _search(factory, tenant, (Embedder(), {"meter": Meter()}), "aluguel")
    assert hit.document_id == many and hit.score == pytest.approx(2 / (RRF_K + 1))


def test_similarity_floor_drops_weak_semantic_candidates(factory):
    tenant = _tenant(factory, "A", "x")
    with factory.begin() as session:
        _doc(session, tenant, "far", "assunto distinto", [0.0, 1.0])
    assert _search(factory, tenant, (Embedder([1.0, 0.0]), {"meter": Meter()}), "palavraausente") == []


@pytest.mark.parametrize("error", [
    AIProviderUnavailable("no key"), UsageLimitExceeded(), ValueError("bad"), KeyError("k"), TypeError("t"),
    SQLTimeoutError("QueuePool limit of size 2 overflow 0 reached"),
])
def test_embedder_failures_fall_back_to_lexical_without_leaking(factory, error):
    tenant = _tenant(factory, "A", "x")
    with factory.begin() as session:
        lexical = _doc(session, tenant, "lex", "aluguel mensal", [1.0, 0.0])
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # the app logger does not propagate to caplog
    hybrid.logger.addHandler(handler)
    try:
        hits = _search(factory, tenant, (Embedder(error=error), {"meter": Meter()}), "aluguel segredo")
    finally:
        hybrid.logger.removeHandler(handler)
    assert [h.document_id for h in hits] == [lexical]
    messages = [record.getMessage() for record in records]
    assert messages == [f"search_hybrid_fallback reason={type(error).__name__}"]


def test_quota_error_falls_back_and_never_embeds(factory):
    tenant = _tenant(factory, "A", "x")
    with factory.begin() as session:
        lexical = _doc(session, tenant, "lex", "aluguel mensal", [1.0, 0.0])
    embedder = Embedder()
    hits = _search(factory, tenant, (embedder, {"meter": Meter(error=UsageLimitExceeded())}), "aluguel")
    assert [h.document_id for h in hits] == [lexical] and embedder.calls == []


def test_invalid_embedding_falls_back(factory):
    tenant = _tenant(factory, "A", "x")
    with factory.begin() as session:
        lexical = _doc(session, tenant, "lex", "aluguel mensal", [1.0, 0.0])
    for vector in ([], [float("nan"), 1.0]):
        hits = _search(factory, tenant, (Embedder(vector), {"meter": Meter()}), "aluguel")
        assert [h.document_id for h in hits] == [lexical]


def test_without_embedder_there_is_no_charge_and_lexical_results(factory):
    tenant = _tenant(factory, "A", "x")
    meter = Meter()
    with factory.begin() as session:
        lexical = _doc(session, tenant, "lex", "aluguel mensal", [1.0, 0.0])
    hits = _search(factory, tenant, (None, {"meter": meter}), "aluguel")
    assert [h.document_id for h in hits] == [lexical] and meter.charged == []


def test_empty_terms_return_nothing_before_charging(factory):
    tenant = _tenant(factory, "A", "x")
    meter, embedder = Meter(), Embedder()
    assert _search(factory, tenant, (embedder, {"meter": meter}), "de a o") == []
    assert meter.charged == [] and embedder.calls == []


def test_embedding_is_charged_once_and_query_is_truncated(factory):
    tenant = _tenant(factory, "A", "x")
    meter, embedder = Meter(), Embedder()
    _search(factory, tenant, (embedder, {"meter": meter}), "aluguel " + "z" * 700)
    assert len(meter.charged) == 1 and len(embedder.calls[0][0]) == hybrid.QUERY_EMBED_CHARS


def test_semantic_side_never_crosses_tenants(factory):
    a, b = _tenant(factory, "A", "x"), _tenant(factory, "B", "y")
    with factory.begin() as session:
        _doc(session, b, "foreign", "assunto de B", [1.0, 0.0])
    assert _search(factory, a, (Embedder(), {"meter": Meter()}), "assunto") == []


def test_embedding_runs_under_a_two_second_deadline_that_also_covers_the_charge(factory):
    import time

    from app.knowledge.openai_provider import _REQUEST_DEADLINE

    tenant = _tenant(factory, "A")
    seen: dict[str, float | None] = {}

    class SlowMeter(Meter):
        def charge(self, *, scope, tokens):
            seen["before_charge"] = time.monotonic()
            time.sleep(0.05)  # the charge spends part of the same budget

    class DeadlineEmbedder(Embedder):
        def embed(self, *, texts):
            seen["deadline"] = _REQUEST_DEADLINE.get()
            return super().embed(texts=texts)

    _search(factory, tenant, (DeadlineEmbedder(), {"meter": SlowMeter()}), "aluguel")
    assert seen["deadline"] == pytest.approx(seen["before_charge"] + hybrid.EMBED_TIMEOUT_SECONDS, abs=0.02)
    assert hybrid.EMBED_TIMEOUT_SECONDS == 2.0 and _REQUEST_DEADLINE.get() is None  # restored after the call


def test_pool_timeout_in_the_meter_falls_back_to_lexical_and_never_embeds(factory):
    tenant = _tenant(factory, "A")
    with factory.begin() as session:
        lexical = _doc(session, tenant, "lex", "aluguel mensal", [1.0, 0.0])
    embedder = Embedder()
    meter = Meter(error=SQLTimeoutError("QueuePool limit of size 2 overflow 0 reached, connection timed out"))
    hits = _search(factory, tenant, (embedder, {"meter": meter}), "aluguel")
    assert [h.document_id for h in hits] == [lexical] and embedder.calls == []
