import assert from "node:assert/strict";
import test from "node:test";
import { CONTENT_SEARCH_LIMIT, buildContentSearchBody, contentSearchErrorMessage, contentSearchState, hitOpenAction, hitToCitation } from "../app/content-search-logic.ts";

const hit = { document_id: "3f2b8c1e-9a4d-4e6f-8b1a-2c3d4e5f6a7b", title: "Contrato.pdf", url: "https://drive.example/c", snippet: "…cláusula de reajuste…", page_number: 3, score: 0.4, source_provider: "google_drive", spaces: [{ id: "s1", name: "Jurídico" }] };

test("corpo do POST: apara, limit 20 e space_ids só com filtro", () => {
  assert.deepEqual(buildContentSearchBody("  reajuste  "), { query: "reajuste", limit: 20 });
  assert.equal(CONTENT_SEARCH_LIMIT, 20);
  assert.deepEqual(buildContentSearchBody("reajuste", ["s1", "s2"]), { query: "reajuste", limit: 20, space_ids: ["s1", "s2"] });
  assert.equal("space_ids" in buildContentSearchBody("reajuste", []), false);
});

test("corpo do POST: menos de 2 caracteres não busca e o termo é limitado a 500", () => {
  assert.equal(buildContentSearchBody(""), null);
  assert.equal(buildContentSearchBody(" a "), null);
  assert.equal(buildContentSearchBody("ab").query, "ab");
  assert.equal(buildContentSearchBody("x".repeat(600)).query.length, 500);
});

test("hit → citação do visualizador", () => {
  assert.deepEqual(hitToCitation(hit), { document_id: hit.document_id, document_name: "Contrato.pdf", excerpt: "…cláusula de reajuste…", page_number: 3, source_url: "https://drive.example/c", source_provider: "google_drive" });
  const bare = hitToCitation({ ...hit, page_number: undefined, url: undefined, source_provider: undefined });
  assert.equal(bare.page_number, null);
  assert.equal(bare.source_url, null);
  assert.equal(bare.source_provider, null);
});

test("abrir: visualizador com document_id válido, senão link externo, senão nada", () => {
  assert.equal(hitOpenAction(hit), "viewer");
  assert.equal(hitOpenAction({ ...hit, document_id: "nao-e-uuid" }), "external");
  assert.equal(hitOpenAction({ ...hit, document_id: "", url: null }), "none");
});

test("estados: ocioso, carregando, erro, sem resultado, resultados", () => {
  const base = { term: "reajuste", loading: false, error: null, results: [] };
  assert.equal(contentSearchState({ ...base, term: "r" }), "idle");
  assert.equal(contentSearchState({ ...base, term: "" }), "idle");
  assert.equal(contentSearchState({ ...base, loading: true, results: [hit] }), "loading");
  assert.equal(contentSearchState({ ...base, error: "falhou" }), "error");
  assert.equal(contentSearchState(base), "empty");
  assert.equal(contentSearchState({ ...base, results: [hit] }), "results");
});

test("erros do endpoint: 403/404/422 têm mensagem própria; o resto cai no messageFor", () => {
  for (const status of [403, 404, 422]) assert.ok(contentSearchErrorMessage(status));
  assert.equal(contentSearchErrorMessage(500), null);
  assert.equal(contentSearchErrorMessage(undefined), null);
});
