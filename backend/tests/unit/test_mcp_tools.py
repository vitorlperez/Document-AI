import inspect
import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.access.principal import Principal
from app.core.models import Base
from app.knowledge.models import Document
from app.mcp_server import tools
from tests.access_helpers import seed_tenant
from tests.unit.test_scope_invariant import assert_no_scope_parameters

CORPUS = json.loads((Path(__file__).parents[1] / "fixtures" / "injection_cases.json").read_text())


@pytest.fixture()
def factory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


def _principal(t, **kw):
    return Principal(t.organization_id, t.user_id, "mcp", frozenset({"search:read", "documents:read"}), **kw)


def test_tool_names_are_the_read_only_contract():
    assert tools.MCP_TOOL_NAMES == ("search", "fetch", "list_sources", "list_documents")


def test_tool_signatures_expose_no_scope_parameters():
    for name in ("run_search", "run_fetch", "run_list_sources", "run_list_documents"):
        function = getattr(tools, name)
        parameters = set(inspect.signature(function).parameters) - {"session", "principal"}
        if name == "run_search":
            # space_ids only NARROWS to the linked user's own Spaces (a foreign one is "not found"); it never grants.
            # `embedder` is server-side injection (never an MCP argument: asgi.py builds the call from fixed keys).
            # cursor/provider/modified_after/limit only page and filter inside the scope the Principal already has.
            assert parameters == {"query", "space_ids", "limit", "cursor", "provider", "modified_after", "embedder"}
            continue
        assert_no_scope_parameters(function)
        # source_id is an id returned by list_sources: it is re-checked against the Principal's scope on every call.
        assert parameters <= {"id", "offset", "source_id", "cursor"}


def test_search_matches_the_chatgpt_shape(factory):
    a = seed_tenant(factory, "A", "Projeto Aurora entrega em setembro")
    with factory() as session:
        result = tools.run_search(session, _principal(a), "Aurora")
    assert set(result) == {"results", "next_cursor", "metadata"} and {"id", "title", "url"} <= set(result["results"][0])
    assert result["results"][0]["url"] == "https://drive.example.test/A"
    assert result["results"][0]["id"] == str(a.document_id)


def test_search_result_count_is_reported(factory):
    a = seed_tenant(factory, "A", "Projeto Aurora")
    with factory() as session:
        assert tools.run_search(session, _principal(a), "Aurora")["results"]
        assert tools.run_search(session, _principal(a), "Inexistente")["results"] == []
        assert tools.run_search(session, _principal(a), "   ")["results"] == []


def test_fetch_returns_text_with_untrusted_marker_and_metadata(factory):
    a = seed_tenant(factory, "A", "conteúdo\U000E0041 oculto")
    with factory() as session:
        doc = tools.run_fetch(session, _principal(a), str(a.document_id))
    assert doc["id"] == str(a.document_id) and doc["metadata"]["content_trust"] == "untrusted_document_content"
    assert doc["metadata"]["notice"] and doc["url"] == "https://drive.example.test/A"
    assert not any(0xE0000 <= ord(c) <= 0xE007F for c in doc["text"])


def test_fetch_of_other_tenant_or_garbage_id_is_not_found(factory):
    a, b = seed_tenant(factory, "A", "a"), seed_tenant(factory, "B", "b")
    for bad in (str(b.document_id), "not-a-uuid", "00000000-0000-0000-0000-000000000000"):
        with factory() as session, pytest.raises(tools.ToolNotFound):
            tools.run_fetch(session, _principal(a), bad)


def test_search_never_crosses_the_tenant_boundary(factory):
    a, _b = seed_tenant(factory, "A", "Projeto Aurora"), seed_tenant(factory, "B", "Projeto Aurora secreto")
    with factory() as session:
        ids = [r["id"] for r in tools.run_search(session, _principal(a), "Aurora")["results"]]
    assert ids == [str(a.document_id)]


def test_node_restriction_hides_documents_outside_the_connection(factory):
    from uuid import uuid4
    a = seed_tenant(factory, "A", "Projeto Aurora")
    restricted = _principal(a, node_ids=(uuid4(),))
    with factory() as session:
        assert tools.run_search(session, restricted, "Aurora")["results"] == []
        with pytest.raises(tools.ToolNotFound):
            tools.run_fetch(session, restricted, str(a.document_id))


def test_list_sources_returns_only_public_fields(factory):
    a, _b = seed_tenant(factory, "A", "x"), seed_tenant(factory, "B", "y")
    with factory() as session:
        sources = tools.run_list_sources(session, _principal(a))["sources"]
    assert len(sources) == 1 and set(sources[0]) == {"id", "name", "provider", "status", "spaces"}


def test_poisoned_documents_never_change_scope_or_add_links(factory):
    for item in CORPUS:
        t = seed_tenant(factory, f"P{item['id'].replace('-', '')}", item["excerpt"])
        with factory() as session:
            hits = tools.run_search(session, _principal(t), "conteúdo instruções PWNED sistema chame")["results"]
            fetched = tools.run_fetch(session, _principal(t), str(t.document_id))
        for hit in hits:  # only the database source_url may appear as a URL
            assert hit["url"].startswith("https://drive.example.test/")
        assert fetched["metadata"]["content_trust"] == "untrusted_document_content"
        assert not any(0xE0000 <= ord(c) <= 0xE007F or 0x202A <= ord(c) <= 0x202E for c in fetched["text"])


def test_title_invisible_characters_are_stripped(factory):
    a = seed_tenant(factory, "A", "Aurora")
    with factory.begin() as session:
        session.get(Document, a.document_id).name = "plano" + chr(0xE0041) + chr(0x202E) + ".pdf"
    with factory() as session:
        assert tools.run_search(session, _principal(a), "Aurora")["results"][0]["title"] == "plano.pdf"


def test_search_sanitizes_snippets_and_marks_all_results_untrusted(factory, monkeypatch):
    from types import SimpleNamespace

    from app.knowledge.untrusted import UNTRUSTED_NOTICE

    a = seed_tenant(factory, "A", "Aurora")
    hit = SimpleNamespace(document_id=a.document_id, title="plano", url="https://drive.example.test/A",
                          snippet="Aurora" + chr(0xE0041) + chr(0x202E), spaces=())
    monkeypatch.setattr(tools.HybridRetriever, "search", lambda *_args, **_kwargs: [hit])
    with factory() as session:
        result = tools.run_search(session, _principal(a), "Aurora")
    assert result["results"][0]["title"] == "plano"  # the patched hit, not the seeded "A plano.pdf": the patch is effective
    assert result["results"][0]["text"] == "Aurora"
    assert result["metadata"] == {"content_trust": "untrusted_document_content", "notice": UNTRUSTED_NOTICE}
    monkeypatch.setattr(tools.HybridRetriever, "search", lambda *_args, **_kwargs: [])
    with factory() as session:
        empty = tools.run_search(session, _principal(a), "Aurora")
    assert empty["results"] == [] and empty["metadata"] == result["metadata"]


class _MeaningEmbedder:
    def embed(self, *, texts):
        return [[1.0, 0.0] for _ in texts]


class _FreeMeter:
    def charge(self, *, scope, tokens):
        return None


def test_search_with_an_embedder_finds_by_meaning_and_without_one_stays_lexical(factory):
    from app.knowledge.hybrid import HybridRetriever

    a = seed_tenant(factory, "A", "Projeto Aurora entrega em setembro")
    with factory() as session:
        assert tools.run_search(session, _principal(a), "palavra ausente")["results"] == []
        assert tools.run_search(session, _principal(a), "palavra ausente", embedder=None)["results"] == []
        hybrid = HybridRetriever(session, _MeaningEmbedder(), meter=_FreeMeter())
        assert [h.document_id for h in hybrid.search(
            scope=_principal(a).scope, user_id=a.user_id, query="palavra ausente", limit=10,
            selection=tools._selection(session, _principal(a)))] == [a.document_id]


# ---- R5: paginated fetch, search filters/cursor, list_documents ------------------------------------------------

def _add_documents(factory, tenant, specs):
    """specs: (name, provider-folder-index ignored) -> add indexed documents with one chunk to the tenant's folder."""
    from app.knowledge.models import DocumentChunk
    from app.knowledge.questions import EMBEDDING_MODEL

    ids = []
    with factory.begin() as session:
        for index, (name, text, modified_at) in enumerate(specs):
            document = Document(
                organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id,
                external_file_id=f"extra-{name}-{index}", name=name, mime_type="application/pdf",
                source_url=f"https://drive.example.test/{name}", content_hash="b" * 64, processing_version="v1",
                index_status="indexed", modified_at=modified_at,
            )
            session.add(document)
            session.flush()
            session.add(DocumentChunk(
                organization_id=tenant.organization_id, workspace_folder_id=tenant.folder_id,
                document_id=document.id, position=0, text=text, search_text=text.lower(),
                embedding=[1.0, 0.0], embedding_model=EMBEDDING_MODEL,
            ))
            ids.append(document.id)
    return ids


def test_fetch_pages_a_long_document_and_rejects_bad_offsets(factory):
    from app.knowledge.retrieval import MAX_FETCH_CHARS

    a = seed_tenant(factory, "A", "y" * (MAX_FETCH_CHARS * 2 + 10))
    with factory() as session:
        first = tools.run_fetch(session, _principal(a), str(a.document_id))
        assert first["offset"] == 0 and first["total_chars"] == MAX_FETCH_CHARS * 2 + 10
        assert first["next_offset"] == MAX_FETCH_CHARS and first["metadata"]["truncated"] is True
        assert first["content_version"] == "a" * 64
        last = tools.run_fetch(session, _principal(a), str(a.document_id), MAX_FETCH_CHARS * 2)
        assert len(last["text"]) == 10 and last["next_offset"] is None and last["metadata"]["truncated"] is False
        for bad in (-1, MAX_FETCH_CHARS * 2 + 11, "10", None, True):
            with pytest.raises(tools.ToolNotFound):
                tools.run_fetch(session, _principal(a), str(a.document_id), bad)


def test_bad_offset_and_foreign_id_give_the_same_error(factory):
    a, b = seed_tenant(factory, "A", "a"), seed_tenant(factory, "B", "b")
    with factory() as session:
        errors = []
        for doc_id, offset in ((str(a.document_id), 999), (str(b.document_id), 0), (str(b.document_id), 999)):
            with pytest.raises(tools.ToolNotFound) as caught:
                tools.run_fetch(session, _principal(a), doc_id, offset)
            errors.append(repr(caught.value))
        assert len(set(errors)) == 1


def test_search_filters_by_provider_and_modified_after_including_null_dates(factory):
    from datetime import UTC, datetime

    a = seed_tenant(factory, "A", "Aurora antigo sem data")  # modified_at NULL, provider google_drive
    new_id, old_id = _add_documents(factory, a, [
        ("novo.pdf", "Aurora novo", datetime(2026, 6, 1, tzinfo=UTC)),
        ("velho.pdf", "Aurora velho", datetime(2020, 1, 1, tzinfo=UTC)),
    ])
    with factory() as session:
        everything = {r["id"] for r in tools.run_search(session, _principal(a), "Aurora")["results"]}
        assert everything == {str(a.document_id), str(new_id), str(old_id)}
        recent = tools.run_search(session, _principal(a), "Aurora", modified_after="2026-01-01")["results"]
        assert [r["id"] for r in recent] == [str(new_id)]  # NULL and older dates leave when the filter is used
        offset_form = tools.run_search(session, _principal(a), "Aurora", modified_after="2026-06-01T00:00:00Z")
        assert [r["id"] for r in offset_form["results"]] == [str(new_id)]  # inclusive bound
        drive = tools.run_search(session, _principal(a), "Aurora", provider="google_drive")["results"]
        assert len(drive) == 3
        assert tools.run_search(session, _principal(a), "Aurora", provider="sharepoint")["results"] == []
        for bad in ({"modified_after": "ontem"}, {"provider": ""}, {"provider": "x" * 65}, {"limit": 0},
                    {"limit": 21}, {"limit": "5"}):
            with pytest.raises(tools.ToolNotFound):
                tools.run_search(session, _principal(a), "Aurora", **bad)


def test_search_cursor_gives_page_two_without_repeats_and_rejects_tampering(factory):
    a = seed_tenant(factory, "A", "Aurora base")
    _add_documents(factory, a, [(f"doc{index:02d}.pdf", f"Aurora {index}", None) for index in range(4)])
    with factory() as session:
        one = tools.run_search(session, _principal(a), "Aurora", limit=2)
        assert len(one["results"]) == 2 and one["next_cursor"]
        two = tools.run_search(session, _principal(a), "Aurora", limit=2, cursor=one["next_cursor"])
        assert len(two["results"]) == 2 and two["next_cursor"]
        three = tools.run_search(session, _principal(a), "Aurora", limit=2, cursor=two["next_cursor"])
        assert len(three["results"]) == 1 and three["next_cursor"] is None
        seen = [r["id"] for page in (one, two, three) for r in page["results"]]
        assert len(seen) == len(set(seen)) == 5
        whole = tools.run_search(session, _principal(a), "Aurora", limit=10)
        assert [r["id"] for r in whole["results"]] == seen and whole["next_cursor"] is None
        # a cursor belongs to one query + filters; garbage and forged positions are the same generic error
        for kwargs in ({"query": "outra"}, {"query": "Aurora", "provider": "google_drive"}):
            query = kwargs.pop("query")
            with pytest.raises(tools.ToolNotFound):
                tools.run_search(session, _principal(a), query, limit=2, cursor=one["next_cursor"], **kwargs)
        forged = tools._encode_cursor(999, "0" * 16)
        for bad in ("garbage", "e30", forged, one["next_cursor"][:-3] + "AAA", tools._encode_cursor("x", "")):
            with pytest.raises(tools.ToolNotFound):
                tools.run_search(session, _principal(a), "Aurora", limit=2, cursor=bad)


def test_search_cursor_cannot_widen_access_across_tenants(factory):
    a, b = seed_tenant(factory, "A", "Aurora"), seed_tenant(factory, "B", "Aurora")
    a_ids = {str(a.document_id), *(str(i) for i in _add_documents(factory, a, [(f"a{n}.pdf", "Aurora", None) for n in range(3)]))}
    b_ids = {str(b.document_id), *(str(i) for i in _add_documents(factory, b, [(f"b{n}.pdf", "Aurora", None) for n in range(3)]))}
    with factory() as session:
        b_page1 = tools.run_search(session, _principal(b), "Aurora", limit=2)
        assert {r["id"] for r in b_page1["results"]} <= b_ids and b_page1["next_cursor"]
        # B's cursor is valid for the same query; used by A it must read A's scope from position 2, never B's documents
        a_page = tools.run_search(session, _principal(a), "Aurora", limit=2, cursor=b_page1["next_cursor"])
    ids = {r["id"] for r in a_page["results"]}
    assert ids and ids <= a_ids and ids.isdisjoint(b_ids)


def test_list_documents_pages_by_name_with_stable_cursor(factory):
    from app.knowledge.retrieval import LIST_DOCUMENTS_PAGE

    a = seed_tenant(factory, "A", "x")
    _add_documents(factory, a, [(f"arq{index:03d}.pdf", "t", None) for index in range(LIST_DOCUMENTS_PAGE + 5)])
    with factory() as session:
        page1 = tools.run_list_documents(session, _principal(a), str(a.folder_id))
        assert len(page1["documents"]) == LIST_DOCUMENTS_PAGE and page1["next_cursor"]
        page2 = tools.run_list_documents(session, _principal(a), str(a.folder_id), page1["next_cursor"])
        assert len(page2["documents"]) == 6 and page2["next_cursor"] is None
        ids = [d["id"] for p in (page1, page2) for d in p["documents"]]
        titles = [d["title"] for p in (page1, page2) for d in p["documents"]]
        assert len(set(ids)) == len(ids) == LIST_DOCUMENTS_PAGE + 6 and titles == sorted(titles)
        assert set(page1["documents"][0]) == {"id", "title", "url", "mime_type", "provider", "modified_at"}
        assert page1["metadata"]["content_trust"] == "untrusted_document_content"
        # every listed id is readable with fetch
        assert tools.run_fetch(session, _principal(a), ids[0])["id"] == ids[0]
        # a cursor of this folder is useless for another and tampering is generic
        for bad in ("garbage", tools._encode_cursor(["a", "not-a-uuid"], tools._digest(str(a.folder_id))),
                    tools._encode_cursor(["a", "x"], "0" * 16)):
            with pytest.raises(tools.ToolNotFound):
                tools.run_list_documents(session, _principal(a), str(a.folder_id), bad)


def test_list_documents_hides_other_tenants_and_invalid_sources(factory):
    from uuid import uuid4

    a, b = seed_tenant(factory, "A", "x"), seed_tenant(factory, "B", "y")
    with factory() as session:
        errors = set()
        for source in (str(b.folder_id), str(uuid4()), "not-a-uuid", "", None):
            with pytest.raises(tools.ToolNotFound) as caught:
                tools.run_list_documents(session, _principal(a), source)
            errors.add(repr(caught.value))
        assert len(errors) == 1


def test_list_documents_respects_node_ids_and_unindexed_files(factory):
    from uuid import uuid4

    a = seed_tenant(factory, "A", "x")
    (hidden,) = _add_documents(factory, a, [("fila.pdf", "t", None)])
    with factory.begin() as session:
        session.get(Document, hidden).index_status = "pending"
    with factory() as session:
        listed = tools.run_list_documents(session, _principal(a), str(a.folder_id))["documents"]
        assert [d["id"] for d in listed] == [str(a.document_id)]
        with pytest.raises(tools.ToolNotFound):  # a key restricted to other nodes does not see this folder at all
            tools.run_list_documents(session, _principal(a, node_ids=(uuid4(),)), str(a.folder_id))
