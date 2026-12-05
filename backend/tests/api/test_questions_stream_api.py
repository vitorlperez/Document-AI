"""POST /questions/stream: same question as /questions, reported as Server-Sent Events."""

import json
import time
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest

from app.api import ingestion
from app.audit_usage.models import UsageRecord
from app.audit_usage.service import monthly_limits
from app.knowledge.models import Conversation, ConversationMessage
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
