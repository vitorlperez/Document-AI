// Busca no conteúdo da Biblioteca (R4): lógica pura, sem React nem rede — testada em tests/content-search.test.mjs.
import type { ContentSearchHit } from "./product/types-and-api";

export const CONTENT_SEARCH_MIN_CHARS = 2;
export const CONTENT_SEARCH_MAX_CHARS = 500;
export const CONTENT_SEARCH_LIMIT = 20;

export type ContentSearchBody = { query: string; limit: number; space_ids?: string[] };

/** Corpo do POST, ou null quando o termo (aparado) é curto demais para buscar. `space_ids` só vai quando há filtro de Espaço. */
export function buildContentSearchBody(query: string, spaceIds: readonly string[] = []): ContentSearchBody | null {
  const text = query.trim().slice(0, CONTENT_SEARCH_MAX_CHARS).trim();
  if (text.length < CONTENT_SEARCH_MIN_CHARS) return null;
  return { query: text, limit: CONTENT_SEARCH_LIMIT, ...(spaceIds.length ? { space_ids: [...spaceIds] } : {}) };
}

/** Mesmo formato de EvidenceCitation (source-reading.tsx) — o que o FileViewerHost entende. */
export type ContentSearchCitation = { document_id: string; document_name: string; excerpt: string; page_number: number | null; source_url: string | null; source_provider: string | null };

export const hitToCitation = (hit: ContentSearchHit): ContentSearchCitation => ({
  document_id: hit.document_id,
  document_name: hit.title,
  excerpt: hit.snippet,
  page_number: hit.page_number ?? null,
  source_url: hit.url ?? null,
  source_provider: hit.source_provider ?? null,
});

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Abrir no visualizador do app; sem document_id válido, cai para o link do provedor (nova aba); sem nenhum dos dois, nada a abrir. */
export function hitOpenAction(hit: ContentSearchHit): "viewer" | "external" | "none" {
  if (UUID.test(hit.document_id ?? "")) return "viewer";
  return hit.url ? "external" : "none";
}

export type ContentSearchState = "idle" | "loading" | "error" | "empty" | "results";

/** Estado da seção: erro vence resultados antigos só quando não há nada a mostrar; carregando vence tudo (a lista anterior sai do caminho). */
export function contentSearchState(input: { term: string; loading: boolean; error: string | null; results: readonly unknown[] }): ContentSearchState {
  if (input.term.trim().length < CONTENT_SEARCH_MIN_CHARS) return "idle";
  if (input.loading) return "loading";
  if (input.error) return "error";
  return input.results.length === 0 ? "empty" : "results";
}

/** Mensagens específicas do endpoint; null deixa o chamador usar messageFor(). */
export function contentSearchErrorMessage(status: number | null | undefined): string | null {
  if (status === 403) return "Você não tem acesso a esta busca.";
  if (status === 404) return "Um dos Espaços selecionados não está mais disponível. Ajuste o filtro e tente de novo.";
  if (status === 422) return "Não foi possível buscar com esse termo. Use entre 2 e 500 caracteres.";
  return null;
}

export const contentSearchCountLabel = (count: number) => `${count} ${count === 1 ? "trecho encontrado" : "trechos encontrados"}`;
