"""T-I1/T-I2 for MCP: the connection reads what its linked user's Spaces allow, and reports Spaces."""

import pytest

from app.access.models import McpConnection, OrganizationAccessSettings
from app.identity.models import AuthIdentity
from app.spaces.models import SpaceMember
from tests.api.test_mcp_server import (  # noqa: F401 -- reuse the MCP harness fixtures
    _make_client,
    _token,
    call,
    factory,
    private_key,
)
from tests.spaces_helpers import seed_world


@pytest.fixture()
def world(factory, private_key):  # noqa: F811
    with factory.begin() as session:
        world = seed_world(session)
        session.add(OrganizationAccessSettings(organization_id=world.organization_id, public_api_enabled=True,
                                               mcp_enabled=True))
        for who in ("eva", "bruno"):
            session.add(AuthIdentity(user_id=world.users[who], provider="workos", provider_subject=who,
                                     verified_email=f"{who}@acme.test"))
            session.add(McpConnection(organization_id=world.organization_id, user_id=world.users[who]))
    return world


@pytest.fixture()
def client(factory, private_key):  # noqa: F811
    with _make_client(factory, private_key) as c:
        yield c


def test_a_connection_cannot_search_or_fetch_outside_its_users_spaces(client, world, private_key):  # noqa: F811
    token = _token(private_key, "eva")  # owner, member of Geral only
    found = call(client, token, "search", {"query": "reajuste"})["result"]["structuredContent"]["results"]
    assert found == []
    fetched = call(client, token, "fetch", {"id": str(world.documents["diretoria"])})["result"]
    assert fetched["isError"] is True
    ok = call(client, token, "fetch", {"id": str(world.documents["politicas"])})["result"]
    assert ok["isError"] is False


def test_entering_the_space_opens_it_on_the_next_call(client, world, private_key, factory):  # noqa: F811
    token = _token(private_key, "eva")
    assert call(client, token, "search", {"query": "reajuste"})["result"]["structuredContent"]["results"] == []
    with factory.begin() as session:
        session.add(SpaceMember(organization_id=world.organization_id, space_id=world.spaces["diretoria"],
                                user_id=world.users["eva"], role="member"))
    results = call(client, token, "search", {"query": "reajuste"})["result"]["structuredContent"]["results"]
    assert [r["id"] for r in results] == [str(world.documents["diretoria"])]
    assert [s["name"] for s in results[0]["spaces"]] == ["Diretoria"]


def test_list_sources_and_search_report_spaces_and_space_ids_narrows(client, world, private_key):  # noqa: F811
    token = _token(private_key, "bruno")
    sources = call(client, token, "list_sources", {})["result"]["structuredContent"]["sources"]
    assert {s["name"]: [x["name"] for x in s["spaces"]] for s in sources} == {"politicas": ["Geral"], "rh": ["RH"]}
    both = call(client, token, "search", {"query": "politica"})["result"]["structuredContent"]["results"]
    assert {r["title"] for r in both} == {"politicas.pdf", "rh.pdf"}
    only_rh = call(client, token, "search", {"query": "politica", "space_ids": [str(world.spaces["rh"])]})
    assert [r["title"] for r in only_rh["result"]["structuredContent"]["results"]] == ["rh.pdf"]


def test_a_space_that_is_not_the_users_does_not_exist(client, world, private_key):  # noqa: F811
    token = _token(private_key, "bruno")
    foreign = call(client, token, "search", {"query": "politica", "space_ids": [str(world.spaces["diretoria"])]})
    assert foreign["result"]["isError"] is True
    malformed = call(client, token, "search", {"query": "politica", "space_ids": ["nope"]})
    assert malformed["result"]["isError"] is True


def test_list_documents_follows_the_users_spaces_and_hides_the_rest(client, world, private_key, factory):  # noqa: F811
    token = _token(private_key, "bruno")  # Geral + RH, not Diretoria
    listed = call(client, token, "list_documents", {"source_id": str(world.folders["rh"])})["result"]
    assert listed["isError"] is False
    assert [d["title"] for d in listed["structuredContent"]["documents"]] == ["rh.pdf"]
    fetched = call(client, token, "fetch", {"id": listed["structuredContent"]["documents"][0]["id"]})["result"]
    assert fetched["isError"] is False
    outside = call(client, token, "list_documents", {"source_id": str(world.folders["diretoria"])})["result"]
    missing = call(client, token, "list_documents", {"source_id": "00000000-0000-0000-0000-000000000000"})["result"]
    garbage = call(client, token, "list_documents", {"source_id": "nope"})["result"]
    assert outside["isError"] and missing == outside == garbage and outside["content"][0]["text"] == "not found"
    with factory.begin() as session:  # entering the Space opens it on the next call
        session.add(SpaceMember(organization_id=world.organization_id, space_id=world.spaces["diretoria"],
                                user_id=world.users["bruno"], role="member"))
    opened = call(client, token, "list_documents", {"source_id": str(world.folders["diretoria"])})["result"]
    assert opened["isError"] is False and len(opened["structuredContent"]["documents"]) == 1


def test_search_filters_and_cursor_work_over_the_wire(client, world, private_key):  # noqa: F811
    token = _token(private_key, "bruno")
    drive = call(client, token, "search", {"query": "politica", "provider": "google_drive", "limit": 1})["result"]
    page = drive["structuredContent"]
    assert drive["isError"] is False and len(page["results"]) == 1 and page["next_cursor"]
    second = call(client, token, "search", {"query": "politica", "provider": "google_drive", "limit": 1,
                                            "cursor": page["next_cursor"]})["result"]["structuredContent"]
    assert second["next_cursor"] is None and second["results"][0]["id"] != page["results"][0]["id"]
    wrong = call(client, token, "search", {"query": "politica", "limit": 1, "cursor": page["next_cursor"]})["result"]
    assert wrong["isError"] is True and wrong["content"][0]["text"] == "not found"
    none = call(client, token, "search", {"query": "politica", "provider": "sharepoint"})["result"]
    assert none["structuredContent"]["results"] == []


def test_fetch_offset_over_the_wire_and_unknown_tool_is_an_error(client, world, private_key):  # noqa: F811
    token = _token(private_key, "bruno")
    doc_id = str(world.documents["rh"])
    first = call(client, token, "fetch", {"id": doc_id})["result"]["structuredContent"]
    assert first["offset"] == 0 and first["next_offset"] is None and first["total_chars"] == len(first["text"])
    bad = call(client, token, "fetch", {"id": doc_id, "offset": first["total_chars"] + 1})["result"]
    assert bad["isError"] is True and bad["content"][0]["text"] == "not found"
    unknown = call(client, token, "does_not_exist", {})
    result = unknown.get("result", {})
    assert unknown.get("error") or result.get("isError") is True
    assert "sources" not in result.get("structuredContent", {})  # never silently answered as list_sources


def test_dispatcher_rejects_unknown_tool_names_without_falling_back(factory, private_key, world, monkeypatch):  # noqa: F811
    import asyncio

    from app.access.principal import Principal
    from app.mcp_server import asgi

    captured = {}

    def capture(run_tool):
        captured["run_tool"] = run_tool
        return real_build(run_tool)

    real_build = asgi.build_server
    monkeypatch.setattr(asgi, "build_server", capture)
    with _make_client(factory, private_key):
        pass
    principal = Principal(world.organization_id, world.users["bruno"], "mcp", frozenset({"search:read", "documents:read"}))
    token = asgi._principal.set(principal)
    try:
        assert asyncio.run(captured["run_tool"]("does_not_exist", {})) is None  # not list_sources' payload
        assert asyncio.run(captured["run_tool"]("list_sources", {})) is not None
    finally:
        asgi._principal.reset(token)
