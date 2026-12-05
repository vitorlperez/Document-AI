"""Generates tests/eval/search_gold/embeddings.json: real embeddings of the golden set's chunk texts and queries.

Opt-in and never run in CI: needs OPENAI_API_KEY and costs cents (one batched call, ~70 short texts). The gate
(tests/integration/test_search_gold_postgres.py) reads the committed file, so it spends nothing per PR.
Rerun only when corpus.json or cases.json change; the gate fails with "texto fora do cache" until then.
"""
import json
import os
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.knowledge.openai_provider import OpenAIQuestionProvider  # noqa: E402
from app.knowledge.questions import EMBEDDING_MODEL  # noqa: E402
from tests.eval.search_gold.codec import encode  # noqa: E402

GOLD = BACKEND / "tests" / "eval" / "search_gold"
QUERY_CHARS = 500  # same truncation as HybridRetriever
PRICE_PER_MILLION_TOKENS_USD = 0.02  # text-embedding-3-small


def gold_texts() -> list[str]:
    corpus = json.loads((GOLD / "corpus.json").read_text(encoding="utf-8"))
    cases = json.loads((GOLD / "cases.json").read_text(encoding="utf-8"))
    return sorted({item["text"] for item in corpus} | {case["query"][:QUERY_CHARS] for case in cases})


def main() -> int:
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        print("OPENAI_API_KEY is required (this script is opt-in)", file=sys.stderr)
        return 2
    texts = gold_texts()
    vectors = OpenAIQuestionProvider(key).embed(texts=texts)
    if len(vectors) != len(texts):
        print("unexpected number of embeddings", file=sys.stderr)
        return 1
    cache = {"model": EMBEDDING_MODEL, "vectors": {text: encode(vector) for text, vector in zip(texts, vectors, strict=True)}}
    (GOLD / "embeddings.json").write_text(json.dumps(cache, ensure_ascii=False, indent=0, sort_keys=True) + "\n", encoding="utf-8")
    tokens = sum(max(1, (len(text) + 3) // 4) for text in texts)
    print(f"{len(texts)} vectors, ~{tokens} tokens (estimated), ~US$ {tokens * PRICE_PER_MILLION_TOKENS_USD / 1e6:.6f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
