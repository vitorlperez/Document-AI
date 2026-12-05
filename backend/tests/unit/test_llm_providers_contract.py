"""Contract of the Claude and OpenRouter answer providers: request, parse, errors, deadline. No network."""

import json
import time
from uuid import UUID

import httpx
import pytest

from app.knowledge.evidence import Evidence
from app.knowledge.llm_providers import _http
from app.knowledge.llm_providers.anthropic import (
    ANTHROPIC_URL,
    ANTHROPIC_VERSION,
    AnthropicQuestionProvider,
    strip_unsupported_schema_keywords,
)
from app.knowledge.llm_providers.openrouter import OPENROUTER_URL, OpenRouterQuestionProvider
from app.knowledge.openai_provider import (
    AIProviderAuthError,
    AIProviderRateLimited,
    AIProviderUnavailable,
    OpenAIQuestionProvider,
    request_deadline,
)

KEY = "sk-secret-provider-key-0123"


@pytest.fixture(autouse=True)
def _isolate_openai_base_url(monkeypatch):
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
OPENAI_KEY = "sk-openai-embeddings-key"
FILES = [{"name": "Contrato.pdf", "chunks": ["Prazo de 12 meses."]}, {"name": "Notas.txt", "chunks": ["Reunião."]}]
REPLIES = {
    "answer": '{"answer":"ok","citations":[1]}',
    "summarize_documents": '{"claims":[{"document_id":"x","text":"t","passages":[1]}]}',
    "assess_summary": '{"assessments":[{"claim_index":0,"verdict":"supported"}]}',
    "classify_intent": '{"intent":"ask_content"}',
    "synthesize_answer": '{"answer":"sintese","citations":[1]}',
    "analyze_file_topics": '{"files":[{"file":1,"topic":"t","matches":true,"evidence":"e"}]}',
    "summarize_file_briefs": '{"summaries":[{"file":1,"summary":"Resumo."},{"file":9,"summary":"fora"}]}',
}


def _evidence() -> list[Evidence]:
    return [
        Evidence(
            document_id=UUID(int=1), document_name="Contrato.pdf", chunk_id=UUID(int=11),
            excerpt="O prazo do contrato é de 12 meses.", page_number=2,
            source_url="https://example.test/1", score=0.9, source_provider="google_drive",
        ),
    ]


def _methods() -> dict[str, object]:
    evidence = _evidence()
    return {
        "answer": lambda p: p.answer(question="Qual o prazo?", evidence=evidence),
        "summarize_documents": lambda p: p.summarize_documents(question="Resuma", evidence=evidence),
        "assess_summary": lambda p: p.assess_summary(
            claims=[{"document_id": str(UUID(int=1)), "text": "t", "passages": [1]}], evidence=evidence),
        "classify_intent": lambda p: p.classify_intent(question="E o segundo?", history=[], context={}),
        "synthesize_answer": lambda p: p.synthesize_answer(
            question="Qual o prazo?", intent="ask_content", sources=evidence, catalog=[]),
        "analyze_file_topics": lambda p: p.analyze_file_topics(question="Contratos?", files=FILES),
        "summarize_file_briefs": lambda p: p.summarize_file_briefs(
            question="O que há?", files=FILES, target_chars=300),
    }


def anthropic_provider() -> AnthropicQuestionProvider:
    return AnthropicQuestionProvider(
        KEY, answer_model="claude-sonnet-5-5", planner_model="claude-haiku-5-5", openai_api_key=OPENAI_KEY)


def openrouter_provider() -> OpenRouterQuestionProvider:
    return OpenRouterQuestionProvider(
        KEY, answer_model="openai/gpt-5-mini", planner_model="openai/gpt-5-nano", openai_api_key=OPENAI_KEY)


def anthropic_reply(text: str) -> dict:
    return {"content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": text}], "stop_reason": "end_turn"}


def openrouter_reply(text: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


PROVIDERS = {
    "anthropic": (anthropic_provider, anthropic_reply, ANTHROPIC_URL),
    "openrouter": (openrouter_provider, openrouter_reply, OPENROUTER_URL),
}
provider_param = pytest.mark.parametrize("name", list(PROVIDERS))


class FakeHttp:
    def __init__(self, monkeypatch, reply=None, status=200):
        self.calls: list[dict] = []
        self.reply, self.status, self.headers, self.error = reply, status, {}, None
        monkeypatch.setattr(httpx, "post", self._post)

    def _post(self, url, *, headers, json, timeout):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        if self.error:
            raise self.error
        request = httpx.Request("POST", url)
        return httpx.Response(self.status, json=self.reply, headers=self.headers, request=request)


@provider_param
@pytest.mark.parametrize("method", list(REPLIES))
def test_each_of_the_seven_methods_parses_the_structured_reply(monkeypatch, name, method):
    make, reply, url = PROVIDERS[name]
    http = FakeHttp(monkeypatch, reply(REPLIES[method]))
    result = _methods()[method](make())
    assert len(http.calls) == 1 and http.calls[0]["url"] == url
    assert result  # parsed, non-empty
    if method == "answer":
        assert result.text == "ok" and result.citation_indexes == [1]
    if method == "summarize_file_briefs":
        assert result == {1: "Resumo."}  # entry 9 is out of range and dropped by the shared parser


def test_anthropic_request_headers_and_body(monkeypatch):
    http = FakeHttp(monkeypatch, anthropic_reply(REPLIES["answer"]))
    _methods()["answer"](anthropic_provider())
    call = http.calls[0]
    assert call["url"] == "https://api.anthropic.com/v1/messages"
    assert call["headers"] == {"x-api-key": KEY, "anthropic-version": ANTHROPIC_VERSION}
    body = call["json"]
    assert list(body) == ["model", "max_tokens", "system", "messages", "output_config"]
    assert body["model"] == "claude-sonnet-5-5"
    assert body["max_tokens"] == 16000
    assert body["system"].startswith("Answer only from the supplied sources.")
    assert body["messages"] == [{"role": "user", "content": body["messages"][0]["content"]}]
    assert body["messages"][0]["content"].startswith("Question: Qual o prazo?")
    assert body["output_config"]["effort"] == "low"
    fmt = body["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"]["additionalProperties"] is False
    assert "temperature" not in body and "tools" not in body and "tool_choice" not in body
    assert "minimum" not in json.dumps(fmt["schema"])  # numeric constraints stripped, callers validate
    assert call["timeout"] <= 30.0


def test_anthropic_planner_model_max_tokens_and_custom_model_passthrough(monkeypatch):
    http = FakeHttp(monkeypatch, anthropic_reply(REPLIES["classify_intent"]))
    _methods()["classify_intent"](anthropic_provider())
    assert http.calls[0]["json"]["model"] == "claude-haiku-5-5"
    assert http.calls[0]["json"]["max_tokens"] == 2000
    anthropic_provider().classify_intent(question="q", history=[], context={}, model="claude-opus-5-5")
    assert http.calls[1]["json"]["model"] == "claude-opus-5-5"


def test_anthropic_non_deterministic_calls_send_medium_effort(monkeypatch):
    http = FakeHttp(monkeypatch, anthropic_reply(REPLIES["summarize_documents"]))
    _methods()["summarize_documents"](anthropic_provider())
    assert http.calls[0]["json"]["output_config"]["effort"] == "medium"


def test_strip_unsupported_keeps_enum_and_required():
    schema = {"type": "object", "additionalProperties": False, "required": ["v"], "properties": {
        "v": {"type": "string", "enum": ["a", "b"]}, "n": {"type": "array", "items": {"type": "integer", "minimum": 1}}}}
    out = strip_unsupported_schema_keywords(schema)
    assert out["properties"]["v"]["enum"] == ["a", "b"] and out["required"] == ["v"]
    assert out["properties"]["n"]["items"] == {"type": "integer"}
    assert schema["properties"]["n"]["items"]["minimum"] == 1  # input untouched


def test_openrouter_request_headers_and_body(monkeypatch):
    http = FakeHttp(monkeypatch, openrouter_reply(REPLIES["answer"]))
    _methods()["answer"](openrouter_provider())
    call = http.calls[0]
    assert call["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert call["headers"] == {"Authorization": f"Bearer {KEY}"}
    body = call["json"]
    assert body["model"] == "openai/gpt-5-mini"
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert body["messages"][0]["content"].startswith("Answer only from the supplied sources.")
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["response_format"]["json_schema"]["name"] == "cited_answer"
    assert body["provider"] == {"require_parameters": True}
    assert body["reasoning"] == {"effort": "low"}
    assert "max_tokens" not in body


def test_openrouter_planner_model_and_max_tokens(monkeypatch):
    http = FakeHttp(monkeypatch, openrouter_reply(REPLIES["classify_intent"]))
    _methods()["classify_intent"](openrouter_provider())
    assert http.calls[0]["json"]["model"] == "openai/gpt-5-nano"
    assert http.calls[0]["json"]["max_tokens"] == 2000


@provider_param
def test_embeddings_stay_on_openai_with_the_openai_key(monkeypatch, name):
    http = FakeHttp(monkeypatch, {"data": [{"embedding": [0.5]}]})
    assert PROVIDERS[name][0]().embed(texts=["a"]) == [[0.5]]
    assert http.calls[0]["url"] == "https://api.openai.com/v1/embeddings"
    assert http.calls[0]["headers"] == {"Authorization": f"Bearer {OPENAI_KEY}"}


def test_embeddings_honour_openai_base_url(monkeypatch):
    http = FakeHttp(monkeypatch, {"data": [{"embedding": [0.5]}]})
    provider = AnthropicQuestionProvider(
        KEY, answer_model="a", planner_model="b", openai_api_key=OPENAI_KEY, base_url="http://vllm:8000/")
    provider.embed(texts=["a"])
    assert http.calls[0]["url"] == "http://vllm:8000/v1/embeddings"


@provider_param
def test_embed_without_openai_key_is_unavailable_and_sends_nothing(monkeypatch, name):
    http = FakeHttp(monkeypatch, {})
    provider = PROVIDERS[name][0]()
    provider.api_key = None
    with pytest.raises(AIProviderUnavailable):
        provider.embed(texts=["a"])
    assert http.calls == []


@provider_param
@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors(monkeypatch, name, status):
    FakeHttp(monkeypatch, {"error": {"message": "nope"}}, status)
    with pytest.raises(AIProviderAuthError) as error:
        _methods()["answer"](PROVIDERS[name][0]())
    assert error.value.status_code == status
    assert KEY not in str(error.value) and KEY not in repr(error.value)


@provider_param
@pytest.mark.parametrize(("header", "expected"), [("7", 7.0), ("500", 30.0), ("x", None), (None, None)])
def test_rate_limit_with_capped_retry_after(monkeypatch, name, header, expected):
    http = FakeHttp(monkeypatch, {}, 429)
    if header is not None:
        http.headers = {"retry-after": header}
    with pytest.raises(AIProviderRateLimited) as error:
        _methods()["answer"](PROVIDERS[name][0]())
    assert error.value.retry_after_seconds == expected


@provider_param
@pytest.mark.parametrize("status", [500, 502, 503, 529])
def test_server_errors_are_unavailable_not_auth_or_rate_limit(monkeypatch, name, status):
    FakeHttp(monkeypatch, {"error": {"type": "overloaded_error"}}, status)
    with pytest.raises(AIProviderUnavailable) as error:
        _methods()["answer"](PROVIDERS[name][0]())
    assert not isinstance(error.value, (AIProviderAuthError, AIProviderRateLimited))
    assert KEY not in str(error.value) and KEY not in repr(error.value)
    assert error.value.__cause__ is None and error.value.__suppress_context__


@provider_param
@pytest.mark.parametrize("failure", [httpx.ConnectTimeout("t"), httpx.ReadTimeout("t"), httpx.ConnectError("c")])
def test_transport_failures_are_unavailable(monkeypatch, name, failure):
    http = FakeHttp(monkeypatch, {})
    http.error = failure
    with pytest.raises(AIProviderUnavailable):
        _methods()["answer"](PROVIDERS[name][0]())


@provider_param
def test_non_json_success_body_is_unavailable(monkeypatch, name):
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(200, content=b"<html>", request=httpx.Request("POST", url)))
    with pytest.raises(AIProviderUnavailable):
        _methods()["answer"](PROVIDERS[name][0]())


@provider_param
def test_expired_deadline_fails_before_any_request(monkeypatch, name):
    http = FakeHttp(monkeypatch, PROVIDERS[name][1](REPLIES["answer"]))
    with request_deadline(time.monotonic() - 1), pytest.raises(AIProviderUnavailable, match="deadline"):
        _methods()["answer"](PROVIDERS[name][0]())
    assert http.calls == []


@provider_param
def test_timeout_is_capped_by_the_remaining_deadline(monkeypatch, name):
    http = FakeHttp(monkeypatch, PROVIDERS[name][1](REPLIES["answer"]))
    with request_deadline(time.monotonic() + 5):
        _methods()["answer"](PROVIDERS[name][0]())
    assert 0 < http.calls[0]["timeout"] <= 5


@provider_param
@pytest.mark.parametrize("text", ["not json", "", "[1, 2]", '{"answer": 3, "citations": []}'])
def test_invalid_or_empty_json_falls_back_like_openai(monkeypatch, name, text):
    """Same outcome as OpenAI for every method: the fallback value, or the same exception type."""
    def outcome(provider) -> dict[str, object]:
        results: dict[str, object] = {}
        for method, call in _methods().items():
            try:
                value = call(provider)
                results[method] = (value.text, value.citation_indexes) if hasattr(value, "text") else value
            except Exception as error:  # noqa: BLE001 - comparing exception types is the point
                results[method] = type(error)
        return results

    baseline = OpenAIQuestionProvider(OPENAI_KEY)
    monkeypatch.setattr(
        OpenAIQuestionProvider, "_post",
        lambda self, path, body: {"output": [{"content": [{"type": "output_text", "text": text}]}]},
    )
    expected = outcome(baseline)
    monkeypatch.undo()
    FakeHttp(monkeypatch, PROVIDERS[name][1](text))
    assert outcome(PROVIDERS[name][0]()) == expected
    if text != "[1, 2]":  # a JSON list makes OpenAIQuestionProvider.answer raise AttributeError (pre-existing); parity above covers it
        assert expected["answer"] == ("", [])


def test_anthropic_reply_without_text_block_yields_the_fallback(monkeypatch):
    """A refusal or a thinking-only reply has no JSON text: the answer falls back to empty."""
    FakeHttp(monkeypatch, {"content": [{"type": "thinking", "thinking": ""}], "stop_reason": "refusal"})
    assert _methods()["answer"](anthropic_provider()).text == ""
    FakeHttp(monkeypatch, {"content": "nope"})
    assert _methods()["answer"](anthropic_provider()).text == ""


def test_openrouter_error_envelope_with_200_yields_the_fallback(monkeypatch):
    FakeHttp(monkeypatch, {"error": {"message": "model does not support json_schema", "code": 400}})
    assert _methods()["answer"](openrouter_provider()).text == ""


@provider_param
def test_keys_are_not_in_repr_nor_in_logs(monkeypatch, name, caplog):
    import logging

    logger = logging.getLogger("document_intelligence.questions")
    logger.addHandler(caplog.handler)
    FakeHttp(monkeypatch, {}, 401)
    try:
        with pytest.raises(AIProviderAuthError):
            _methods()["answer"](PROVIDERS[name][0]())
    finally:
        logger.removeHandler(caplog.handler)
    assert KEY not in repr(PROVIDERS[name][0]()) and KEY not in caplog.text
    assert _http.logger is logger


def _warnings():
    import logging

    logger = logging.getLogger("document_intelligence.questions")
    records: list[str] = []

    class Handler(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Handler(level=logging.WARNING)
    logger.addHandler(handler)
    return records, lambda: logger.removeHandler(handler)


@pytest.mark.parametrize("body", [{"error": {"type": "invalid_request_error", "message": f"bad {KEY}"}}, {"x": 1}])
@provider_param
def test_4xx_logs_status_and_error_type_but_never_the_body(monkeypatch, name, body):
    FakeHttp(monkeypatch, body, 400)
    records, stop = _warnings()
    try:
        with pytest.raises(AIProviderUnavailable):
            _methods()["answer"](PROVIDERS[name][0]())
    finally:
        stop()
    text = " ".join(records)
    assert "status=400" in text and KEY not in text
    assert ("error_type=invalid_request_error" in text) is ("error" in body)


def test_anthropic_logs_stop_reason_and_category_when_not_end_turn(monkeypatch):
    FakeHttp(monkeypatch, {
        "content": [], "stop_reason": "refusal", "stop_details": {"type": "refusal", "category": "cyber"},
    })
    records, stop = _warnings()
    try:
        assert _methods()["answer"](anthropic_provider()).text == ""
    finally:
        stop()
    assert any("stop_reason=refusal category=cyber" in text for text in records)


def test_anthropic_end_turn_logs_no_warning(monkeypatch):
    FakeHttp(monkeypatch, anthropic_reply(REPLIES["answer"]))
    records, stop = _warnings()
    try:
        _methods()["answer"](anthropic_provider())
    finally:
        stop()
    assert records == []


@pytest.mark.parametrize(("model", "has_reasoning"), [
    ("openai/gpt-5-mini", True), ("openai/o3-mini", True),
    ("anthropic/claude-sonnet-5.5", False), ("meta-llama/llama-4", False),
])
def test_openrouter_reasoning_only_for_openai_reasoning_models(monkeypatch, model, has_reasoning):
    http = FakeHttp(monkeypatch, openrouter_reply(REPLIES["answer"]))
    provider = OpenRouterQuestionProvider(KEY, answer_model=model, planner_model=model)
    _methods()["answer"](provider)
    body = http.calls[0]["json"]
    assert ("reasoning" in body) is has_reasoning
    assert body["provider"] == {"require_parameters": True}
