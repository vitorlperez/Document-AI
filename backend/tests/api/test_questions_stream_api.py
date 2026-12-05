"""POST /questions/stream: same question as /questions, reported as Server-Sent Events."""

import asyncio
import json
import logging
import threading
import time
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest

from app.api import ingestion
from app.audit_usage.models import UsageRecord
from app.audit_usage.service import monthly_limits
from app.core.logging import provider_call_count
from app.entitlements.errors import EntitlementError
from app.knowledge.models import Conversation, ConversationMessage
from app.knowledge.questions import QuestionService
from tests.api.test_multiscope_questions_api import (
    RecordingProvider,
    corpus,  # noqa: F401 -- same two-tool corpus as the plain route
)
from tests.api.test_text_search_api import (
    login,
    search_api,  # noqa: F401 -- explicitly reuse the established isolated API fixture
)

SELECTION = {"scope": "selection", "providers": ["google_drive"]}


def post(client, organization_id, path="questions/stream", **body):
    return client.post(
        f"/organizations/{organization_id}/{path}",
        json={"question": "When does the campaign launch?", **(body or {"scope": "organization"})},
    )


def events(response) -> list[tuple[str, dict]]:
    parsed = []
    for block in response.text.split("\n\n"):
        if not block or block.startswith(":"):
            continue
        name, data = block.split("\n")
        parsed.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return parsed


def questions_used(factory) -> int:
    with factory() as session:
        return sum(row.quantity for row in session.query(UsageRecord).filter_by(metric="questions"))


def stored_messages(factory) -> int:
    with factory() as session:
        return session.query(ConversationMessage).count()


@pytest.mark.parametrize("agent", [False, True])
def test_answer_event_equals_the_plain_route_payload(corpus, agent):  # noqa: F811
    client, factory, _, organization_id, _, _ = corpus
    client.app.state.settings.agent_tools_enabled = agent
    body = SELECTION
    conversation_id = post(client, organization_id, "questions", **body).json()["conversation_id"]
    body = {**body, "conversation_id": conversation_id}
    plain = post(client, organization_id, "questions", **body)
    used, stored = questions_used(factory), stored_messages(factory)

    streamed = post(client, organization_id, **body)

    assert plain.status_code == streamed.status_code == 200
    assert streamed.headers["content-type"].startswith("text/event-stream")
    assert streamed.headers["cache-control"] == "no-cache"
    assert streamed.headers["x-accel-buffering"] == "no"
    received = events(streamed)
    assert [name for name, _ in received[:-1]] == ["phase"] * (len(received) - 1)
    assert received[-1] == ("answer", plain.json())
    phases = [data for name, data in received if name == "phase"]
    if agent:
        assert [data["phase"] for data in phases] == ["understanding", "searching", "reading", "writing"]
        assert phases[2]["passages"] >= 1
    else:
        assert phases == [{"phase": "understanding"}, {"phase": "writing"}]
    # Same accounting and same persistence as one plain question.
    assert questions_used(factory) == used + 1
    assert stored_messages(factory) == stored + 2


def test_new_conversation_is_committed_and_returned(corpus):  # noqa: F811
    client, factory, _, organization_id, _, _ = corpus
    answer = events(post(client, organization_id))[-1]
    assert answer[0] == "answer"
    saved = client.get(f"/organizations/{organization_id}/conversations/{answer[1]['conversation_id']}")
    assert [item["role"] for item in saved.json()["messages"]] == ["user", "assistant"]
    assert questions_used(factory) == 1


def test_exhausted_quota_is_an_error_event_with_the_plain_body_and_nothing_persisted(corpus):  # noqa: F811
    client, factory, _, organization_id, _, provider = corpus
    now = datetime.now(UTC)
    with factory.begin() as session:
        session.add(UsageRecord(
            organization_id=organization_id, period_start=date(now.year, now.month, 1),
            metric="questions", quantity=monthly_limits()["questions"],
        ))
    plain = post(client, organization_id, "questions")
    streamed = events(post(client, organization_id))
    assert plain.status_code == 429
    assert streamed[-1] == ("error", {"status": 429, **plain.json()})
    assert provider.embeds == provider.answers == []
    assert questions_used(factory) == monthly_limits()["questions"]
    with factory() as session:
        assert session.query(Conversation).count() == 0


def test_provider_failure_counts_one_attempt_and_reports_503(corpus):  # noqa: F811
    client, factory, _, organization_id, _, _ = corpus
    client.app.state.semantic_provider = RecordingProvider(fail_at="embed")
    response = post(client, organization_id)
    assert events(response)[-1] == ("error", {"status": 503, "detail": "AI provider unavailable"})
    assert "secret" not in response.text
    assert questions_used(factory) == 1


def test_unexpected_failure_is_a_safe_500_event(corpus, monkeypatch):  # noqa: F811
    client, factory, _, organization_id, _, provider = corpus

    def broken(*, texts):
        raise RuntimeError("secret internals")

    monkeypatch.setattr(provider, "embed", broken)
    response = post(client, organization_id)
    assert events(response)[-1] == ("error", {"status": 500, "detail": "Internal Server Error"})
    assert "secret" not in response.text
    assert stored_messages(factory) == 0


def test_refusals_are_plain_http_before_any_stream(corpus):  # noqa: F811
    client, factory, gateway, organization_id, _, provider = corpus
    cases = [
        ({"scope": "folder"}, 422),
        ({"scope": "selection"}, 422),
        ({"scope": "organization", "space_ids": [str(uuid4())]}, 404),
        ({"scope": "organization", "conversation_id": str(uuid4())}, 403),
    ]
    for body, expected in cases:
        plain = post(client, organization_id, "questions", **body)
        streamed = post(client, organization_id, **body)
        assert (plain.status_code, streamed.status_code) == (expected, expected), body
        assert streamed.headers["content-type"] == "application/json"
    login(client, gateway, code="outsider", email="outsider@example.test", subject="outsider")
    assert post(client, organization_id).status_code == 403
    client.cookies.clear()
    assert post(client, organization_id).status_code == 401
    assert provider.embeds == provider.answers == []
    assert questions_used(factory) == 0


def test_idle_stream_sends_ping_comments(corpus, monkeypatch):  # noqa: F811
    client, _, _, organization_id, _, provider = corpus
    monkeypatch.setattr(ingestion, "SSE_PING_SECONDS", 0.01)
    embed = provider.embed

    def slow(*, texts):
        time.sleep(0.1)
        return embed(texts=texts)

    monkeypatch.setattr(provider, "embed", slow)
    response = post(client, organization_id)
    assert ": ping\n\n" in response.text
    assert events(response)[-1][0] == "answer"


def join_question_threads() -> None:
    for thread in threading.enumerate():
        if thread.name == "question-stream":
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.mark.parametrize(("fail_at", "status"), [(None, 200), ("embed", 503)])
def test_the_end_of_the_question_is_logged(corpus, caplog, monkeypatch, fail_at, status):  # noqa: F811
    client, _, _, organization_id, _, _ = corpus
    # The application logger does not propagate to the root, where caplog listens.
    application = logging.getLogger("document_intelligence")
    monkeypatch.setattr(application, "propagate", False)
    monkeypatch.setattr(application, "handlers", [*application.handlers, caplog.handler])
    provider = client.app.state.semantic_provider = RecordingProvider(fail_at=fail_at)
    embed = provider.embed

    def stream_opened() -> list:
        return [item for item in caplog.records if getattr(item, "event", None) == "request_complete"
                and item.path.endswith("/questions/stream")]

    def counted(*, texts):
        # Count like a real provider, and only after the stream opened, so request_complete saw none.
        deadline = time.monotonic() + 5
        while not stream_opened() and time.monotonic() < deadline:
            time.sleep(0.01)
        provider_call_count(increment=True)
        return embed(texts=texts)

    monkeypatch.setattr(provider, "embed", counted)
    with caplog.at_level(logging.INFO):
        client.post(
            f"/organizations/{organization_id}/questions/stream",
            json={"question": "When does the campaign launch?", "scope": "organization"},
            headers={"x-request-id": "stream-log-test"},
        )
    [record] = [item for item in caplog.records if getattr(item, "event", None) == "question_stream_complete"]
    [opened] = stream_opened()
    assert (record.request_id, record.status) == ("stream-log-test", status)
    assert record.elapsed_ms >= 0
    # The trace is shared with the worker thread: the calls made there are counted.
    assert record.provider_call_count == len(provider.embeds) == 1 > opened.provider_call_count == 0


def test_a_full_stream_pool_is_a_plain_503_and_slots_are_returned(corpus, monkeypatch):  # noqa: F811
    client, factory, _, organization_id, _, provider = corpus
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(ingestion, "_stream_slots", slots)
    assert slots.acquire(blocking=False)

    refused = post(client, organization_id)

    assert refused.status_code == 503
    assert refused.headers["content-type"] == "application/json"
    assert refused.json() == {"detail": "too many questions in progress"}
    assert provider.embeds == [] and questions_used(factory) == 0
    slots.release()
    for _ in range(2):  # one slot serves one question after another, including after a failure
        client.app.state.semantic_provider = RecordingProvider(fail_at="embed")
        assert events(post(client, organization_id))[-1][1]["status"] == 503
        join_question_threads()


def test_a_client_that_leaves_mid_stream_still_gets_the_answer_committed(corpus, monkeypatch):  # noqa: F811
    client, factory, _, organization_id, _, provider = corpus
    monkeypatch.setattr(ingestion, "SSE_PING_SECONDS", 0.01)
    client_gone = threading.Event()
    embed = provider.embed

    def waits_for_the_disconnect(*, texts):
        assert client_gone.wait(timeout=5)
        return embed(texts=texts)

    monkeypatch.setattr(provider, "embed", waits_for_the_disconnect)
    request = client.build_request(
        "POST", f"/organizations/{organization_id}/questions/stream",
        json={"question": "When does the campaign launch?", "scope": "organization"},
        headers={"origin": client.app.state.settings.public_app_url.__str__().rstrip("/")},
    )
    body = request.read()
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": request.url.path, "raw_path": request.url.raw_path,
        "query_string": b"", "root_path": "", "server": ("testserver", 80), "client": ("testclient", 50000),
        "headers": [(name.lower(), value) for name, value in request.headers.raw],
    }
    received: list[bytes] = []

    async def drive() -> None:
        first_chunk = asyncio.Event()
        incoming = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            if incoming:
                return incoming.pop()
            await first_chunk.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body" and message.get("body"):
                received.append(message["body"])
                first_chunk.set()

        await asyncio.wait_for(client.app(scope, receive, send), timeout=5)

    asyncio.run(drive())
    assert received[0].startswith(b"event: phase")
    assert not any(chunk.startswith(b"event: answer") for chunk in received)
    client_gone.set()
    join_question_threads()

    assert stored_messages(factory) == 2
    assert questions_used(factory) == 1


def test_value_error_is_the_same_422_as_the_plain_route(corpus, monkeypatch):  # noqa: F811
    client, _, _, organization_id, _, _ = corpus

    def refuse(self, **_):
        raise ValueError("question is not answerable")

    monkeypatch.setattr(QuestionService, "ask_scope", refuse)
    plain = post(client, organization_id, "questions")
    assert plain.status_code == 422
    assert events(post(client, organization_id))[-1] == ("error", {"status": 422, **plain.json()})


def test_entitlement_error_keeps_its_body_and_blockers(corpus, monkeypatch):  # noqa: F811
    client, _, _, organization_id, _, _ = corpus

    def refuse(self, **_):
        error = EntitlementError("plan_limit", "plan limit reached", limit=1, used=2, upgrade_to="pro")
        error.blockers = [{"code": "too_many_members"}]
        raise error

    monkeypatch.setattr(QuestionService, "ask_scope", refuse)
    plain = post(client, organization_id, "questions")
    assert plain.status_code == 402 and plain.json()["blockers"]
    assert events(post(client, organization_id))[-1] == ("error", {"status": 402, **plain.json()})
