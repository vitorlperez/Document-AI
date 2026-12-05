"""Snapshot of the exact OpenAI request (path + body, key order included) of every LLM call and embed.

The fixture guards byte-identical payloads across refactors of OpenAIQuestionProvider. It is only
rewritten on purpose: UPDATE_OPENAI_PAYLOAD_SNAPSHOT=1 pytest tests/unit/test_openai_payload_snapshot.py
"""

import json
import os
from pathlib import Path
from uuid import UUID

import pytest

from app.knowledge import openai_provider
from app.knowledge.evidence import Evidence
from app.knowledge.openai_provider import OpenAIQuestionProvider

FIXTURE = Path(__file__).with_name("openai_payload_snapshot.json")
NONCE = "snapnonce"

PLANNER_FILES = [
    {"name": "Contrato.pdf", "chunks": ["Cláusula 1: prazo de 12 meses.\u200b", "Cláusula 2: multa de 10%."]},
    {"name": "Notas.txt", "chunks": ["Reunião de alinhamento."]},
]


def _evidence() -> list[Evidence]:
    return [
        Evidence(
            document_id=UUID(int=1), document_name="Contrato.pdf", chunk_id=UUID(int=11),
            excerpt="O prazo do contrato é de 12 meses.", page_number=2,
            source_url="https://example.test/1", score=0.9, source_provider="google_drive",
        ),
        Evidence(
            document_id=UUID(int=2), document_name="Notas.txt", chunk_id=UUID(int=12),
            excerpt="Reunião de alinhamento com o time.", page_number=None,
            source_url="https://example.test/2", score=0.5, source_provider=None,
        ),
    ]


def _output(text: str) -> dict[str, object]:
    return {"output": [{"content": [{"type": "output_text", "text": text}]}]}


def _calls() -> list[tuple[str, object]]:
    """(case id, callable receiving a provider) in a stable order."""
    evidence = _evidence()
    return [
        ("embed", lambda p: p.embed(texts=["alpha", "beta"])),
        ("answer", lambda p: p.answer(question="Qual o prazo do contrato?", evidence=evidence)),
        ("answer_inventory", lambda p: p.answer(question="Quais documentos existem?", evidence=evidence)),
        ("summarize_documents", lambda p: p.summarize_documents(question="Resuma", evidence=evidence)),
        ("assess_summary", lambda p: p.assess_summary(
            claims=[{"document_id": str(UUID(int=1)), "text": "Prazo de 12 meses.", "passages": [1]}],
            evidence=evidence,
        )),
        ("classify_intent", lambda p: p.classify_intent(
            question="E o segundo?", history=[{"role": "user", "content": "oi"}], context={"scope": "all"},
        )),
        ("classify_intent_custom_model", lambda p: p.classify_intent(
            question="E o segundo?", history=[], context={}, model="gpt-4o-mini",
        )),
        ("synthesize_answer_content", lambda p: p.synthesize_answer(
            question="Qual o prazo?", intent="ask_content", sources=evidence,
            catalog=[{"name": "Contrato.pdf", "status": "indexed"}], previous_answer="Resposta anterior.",
        )),
        ("synthesize_answer_inventory", lambda p: p.synthesize_answer(
            question="Liste os arquivos", intent="list_files", sources=evidence, catalog=[],
        )),
        ("synthesize_answer_custom_model", lambda p: p.synthesize_answer(
            question="Qual o prazo?", intent="ask_content", sources=evidence, catalog=[], model="gpt-4o",
        )),
        ("analyze_file_topics", lambda p: p.analyze_file_topics(question="Contratos?", files=PLANNER_FILES)),
        ("summarize_file_briefs", lambda p: p.summarize_file_briefs(
            question="O que há na pasta?", files=PLANNER_FILES, target_chars=300,
        )),
    ]


def _reply_for(path: str, body: dict[str, object]) -> dict[str, object]:
    if path == "/v1/embeddings":
        return {"data": [{"embedding": [0.0]}, {"embedding": [1.0]}]}
    name = body["text"]["format"]["name"]  # type: ignore[index]
    return _output({
        "cited_answer": '{"answer":"ok","citations":[1]}',
        "document_claims": '{"claims":[]}',
        "claim_assessments": '{"assessments":[]}',
        "agent_intent": '{"intent":"x"}',
        "file_topics": '{"files":[]}',
        "file_summaries": '{"summaries":[]}',
    }[name])


def _capture() -> str:
    recorded: list[dict[str, object]] = []
    current = {"case": ""}

    def fake_post(self: OpenAIQuestionProvider, path: str, body: dict[str, object]) -> dict[str, object]:
        recorded.append({"case": current["case"], "path": path, "payload": body})
        return _reply_for(path, body)

    original_fence = openai_provider.fence_sources
    original_post = OpenAIQuestionProvider._post
    openai_provider.fence_sources = lambda sources, *, nonce=None: original_fence(sources, nonce=NONCE)
    OpenAIQuestionProvider._post = fake_post  # type: ignore[method-assign]
    try:
        for case, call in _calls():
            current["case"] = case
            call(OpenAIQuestionProvider("key"))
        current["case"] = "answer_unfenced"
        OpenAIQuestionProvider("key", fence_sources_enabled=False).answer(
            question="Qual o prazo do contrato?", evidence=_evidence()
        )
    finally:
        openai_provider.fence_sources = original_fence
        OpenAIQuestionProvider._post = original_post  # type: ignore[method-assign]
    # No sort_keys: key order is part of the byte-identical contract.
    return json.dumps(recorded, ensure_ascii=False, indent=2) + "\n"


def test_openai_payloads_are_byte_identical_to_snapshot():
    captured = _capture()
    if os.environ.get("UPDATE_OPENAI_PAYLOAD_SNAPSHOT") == "1":
        FIXTURE.write_text(captured, encoding="utf-8")
    assert FIXTURE.exists(), "snapshot fixture missing"
    assert captured == FIXTURE.read_text(encoding="utf-8")


def test_snapshot_covers_every_llm_method_and_embed():
    cases = {entry["case"] for entry in json.loads(FIXTURE.read_text(encoding="utf-8"))}
    expected = {
        "embed", "answer", "summarize_documents", "assess_summary", "classify_intent",
        "synthesize_answer_content", "analyze_file_topics", "summarize_file_briefs",
    }
    assert expected <= cases


@pytest.mark.parametrize("case", ["summarize_documents", "assess_summary"])
def test_summaries_do_not_carry_determinism_options(case):
    entry = next(e for e in json.loads(FIXTURE.read_text(encoding="utf-8")) if e["case"] == case)
    assert "reasoning" not in entry["payload"] and "temperature" not in entry["payload"]
