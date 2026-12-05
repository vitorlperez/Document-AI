"""Golden set de busca (sem LLM): recall@10 e MRR por tag contra um baseline versionado.

O corpus é 100% sintético (``tests/eval/search_gold``). O teste falha se alguma tag cair abaixo do baseline; subir o
baseline é um commit consciente, junto da melhoria (``SEARCH_GOLD_UPDATE=1`` regrava o modo lexical e imprime a tabela).
"""
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from app.access.models import ALL_SCOPES
from app.access.principal import Principal
from app.access.scope import ScopedAccess
from app.knowledge.models import Document, DocumentChunk
from app.knowledge.hybrid import HybridRetriever
from app.knowledge.questions import EMBEDDING_MODEL
from app.knowledge.retrieval import RetrievalService
from app.knowledge.similarity import PgVectorSimilarity
from tests.access_helpers import seed_tenant
from tests.eval.search_gold.codec import decode
from tests.integration.test_pgvector_search import engine  # noqa: F401

pytestmark = pytest.mark.postgres

GOLD = Path(__file__).resolve().parents[1] / "eval" / "search_gold"
TOLERANCE = 1e-9


def _load(name: str):
    return json.loads((GOLD / name).read_text(encoding="utf-8"))


def evaluate(search, cases: list[dict]) -> dict[str, dict[str, float]]:
    """recall@10 e MRR por tag; em ``negative`` as duas métricas são a fração de consultas que voltam vazias."""
    sums: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0, 0])
    for case in cases:
        returned = search(case["query"])[:10]
        expected = case["expected"]
        if not expected:
            recall = mrr = 1.0 if not returned else 0.0
        else:
            recall = len(set(expected) & set(returned)) / len(expected)
            mrr = next((1 / (i + 1) for i, key in enumerate(returned) if key in expected), 0.0)
        bucket = sums[case["tag"]]
        bucket[0] += recall
        bucket[1] += mrr
        bucket[2] += 1
    return {tag: {"recall@10": round(r / n, 4), "mrr": round(m / n, 4)} for tag, (r, m, n) in sorted(sums.items())}


class CachedEmbedder:
    """Reads the committed real embeddings (scripts/search_gold_embed.py); never calls OpenAI."""

    def __init__(self):
        self.vectors = _load("embeddings.json")["vectors"]

    def embed(self, *, texts: list[str]) -> list[list[float]]:
        missing = [text for text in texts if text not in self.vectors]
        if missing:  # RuntimeError is not a hybrid fallback reason: the gate must fail loudly
            raise RuntimeError("texto fora do cache: rode scripts/search_gold_embed.py")
        return [decode(self.vectors[text]) for text in texts]


class FreeMeter:
    def charge(self, *, scope, tokens):
        return None


def _seed(factory, embedder: CachedEmbedder):
    """Corpus of the golden set under one tenant; chunk vectors come from the committed cache."""
    tenant = seed_tenant(factory, "Gold", "documento de semeadura")
    keys: dict[object, str] = {}
    with factory.begin() as session:
        # seed_tenant stores a 2-d vector, which pgvector cannot cast to vector(1536)
        session.query(DocumentChunk).filter_by(document_id=tenant.document_id).update(
            {"embedding": [0.0] * 1535 + [1.0]})
        for item in _load("corpus.json"):
            document = Document(
                organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id,
                external_file_id=item["key"], name=item["name"], mime_type="application/pdf",
                source_url=f"https://drive.example.test/{item['key']}", content_hash="c" * 64,
                processing_version="v1", index_status="indexed")
            session.add(document)
            session.flush()
            keys[document.id] = item["key"]
            session.add(DocumentChunk(
                organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id,
                document_id=document.id, position=0, text=item["text"], search_text=item["text"].lower(),
                embedding=embedder.embed(texts=[item["text"]])[0],
                embedding_model=EMBEDDING_MODEL))
    return tenant, keys


def _measure(factory, mode: str) -> dict[str, dict[str, float]]:
    embedder = CachedEmbedder()
    tenant, keys = _seed(factory, embedder)
    with factory() as session:
        principal = Principal(tenant.organization_id, tenant.user_id, "api_key", ALL_SCOPES)
        selection = ScopedAccess(session, principal).selection(None)
        service = (HybridRetriever(session, embedder, similarity=PgVectorSimilarity(), meter=FreeMeter())
                   if mode == "hybrid" else RetrievalService(session))

        def search(query: str) -> list[str]:
            hits = service.search(scope=principal.scope, user_id=tenant.user_id, query=query,
                                  selection=selection, limit=10)
            return [keys[hit.document_id] for hit in hits if hit.document_id in keys]

        return evaluate(search, _load("cases.json"))


def _report(mode: str, measured: dict[str, dict[str, float]]) -> None:
    baseline_file = GOLD / "baseline.json"
    if os.environ.get("SEARCH_GOLD_UPDATE") == "1":
        data = json.loads(baseline_file.read_text()) if baseline_file.exists() else {}
        data[mode] = measured
        baseline_file.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    sys.stdout.write(f"\ngolden set ({mode})  tag        recall@10   mrr\n")
    for tag, values in measured.items():
        sys.stdout.write(f"                      {tag:<10} {values['recall@10']:<11} {values['mrr']}\n")


def _assert_not_below(measured, floor_by_tag, label: str) -> None:
    assert set(measured) == set(floor_by_tag)
    for tag, floor in floor_by_tag.items():
        for metric, value in floor.items():
            assert measured[tag][metric] >= value - TOLERANCE, f"{label} {tag}.{metric}: {measured[tag][metric]} < {value}"


def test_golden_set_lexical_does_not_regress(engine, capsys):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    measured = _measure(factory, "lexical")
    with capsys.disabled():
        _report("lexical", measured)
    _assert_not_below(measured, _load("baseline.json")["lexical"], "lexical")


def test_golden_set_hybrid_is_at_least_lexical_on_every_tag(engine, capsys):  # noqa: F811
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    lexical = _load("baseline.json")["lexical"]  # the lexical gate already pins today's numbers
    hybrid = _measure(factory, "hybrid")
    with capsys.disabled():
        _report("hybrid", hybrid)
    _assert_not_below(hybrid, lexical, "hybrid vs lexical")
    _assert_not_below(hybrid, _load("baseline.json")["hybrid"], "hybrid baseline")
    assert hybrid["semantic"]["recall@10"] > 0 and hybrid["semantic"]["mrr"] > 0
    assert hybrid["negative"]["recall@10"] == 1.0
