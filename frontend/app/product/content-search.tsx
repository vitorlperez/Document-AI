"use client";

import { CircleAlert, FileText } from "lucide-react";
import { useEffect, useState } from "react";
import { ApiError, ProviderMark, api, messageFor, type ContentSearchHit, type ContentSearchResponse } from "./types-and-api";
import { Spinner } from "../ui";
import { buildContentSearchBody, contentSearchCountLabel, contentSearchErrorMessage, contentSearchState, hitOpenAction } from "../content-search-logic";

type Snapshot = { key: string; results: ContentSearchHit[]; error: string | null };

/** Seção "Encontrado no conteúdo": POST /organizations/{id}/search com o mesmo termo e o mesmo filtro de Espaço da busca por nome. Sem paginação (só os 20 melhores). */
export function ContentSearch({ organizationId, term, spaceIds, onOpen }: { organizationId: string; term: string; spaceIds: readonly string[]; onOpen: (hit: ContentSearchHit) => void }) {
  const body = buildContentSearchBody(term, spaceIds);
  const [attempt, setAttempt] = useState(0);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const bodyJson = body ? JSON.stringify(body) : null;
  const key = bodyJson ? `${attempt}|${bodyJson}` : null;
  useEffect(() => {
    if (!bodyJson || !key) return;
    const controller = new AbortController();
    api<ContentSearchResponse>(`/organizations/${organizationId}/search`, { method: "POST", body: bodyJson, signal: controller.signal, cache: "no-store" })
      .then((response) => { if (!controller.signal.aborted) setSnapshot({ key, results: response.results ?? [], error: null }); })
      .catch((caught: unknown) => { if (!controller.signal.aborted) setSnapshot({ key, results: [], error: (caught instanceof ApiError ? contentSearchErrorMessage(caught.status) : null) ?? messageFor(caught) }); });
    return () => controller.abort();
  }, [organizationId, bodyJson, key]);
  const current = snapshot && snapshot.key === key ? snapshot : null;
  const results = current?.results ?? [];
  const state = contentSearchState({ term, loading: Boolean(key) && !current, error: current?.error ?? null, results });
  if (state === "idle") return null;
  return <section aria-labelledby="content-search-title" className="mt-4 border-t border-line pt-3">
    <h3 id="content-search-title" className="flex items-center gap-2 text-sm font-semibold text-ink">Encontrado no conteúdo{state === "loading" && <Spinner size={14} className="text-muted-foreground" />}</h3>
    <p className="sr-only" role="status" aria-live="polite">{state === "loading" ? "Buscando no conteúdo…" : state === "empty" ? "Nada encontrado no conteúdo." : state === "results" ? contentSearchCountLabel(results.length) : ""}</p>
    {state === "loading" && <p className="mt-2 text-sm text-muted-foreground">Buscando no conteúdo dos arquivos…</p>}
    {state === "error" && <div role="alert" className="mt-2 flex flex-wrap items-center gap-2 text-sm text-rose-700"><CircleAlert size={16} aria-hidden="true" />{current?.error}<button type="button" onClick={() => setAttempt((value) => value + 1)} className="font-semibold text-primary underline">Tentar novamente</button></div>}
    {state === "empty" && <p className="mt-2 text-sm text-muted-foreground">Nada encontrado no conteúdo dos arquivos.</p>}
    {state === "results" && <ul className="mt-2 max-h-[40vh] divide-y divide-line overflow-y-auto">{results.map((hit) => {
      const action = hitOpenAction(hit);
      return <li key={hit.document_id + (hit.page_number ?? "")}>
        <button type="button" disabled={action === "none"} onClick={() => onOpen(hit)} className="flex w-full min-w-0 items-start gap-3 py-2.5 text-left hover:bg-sage disabled:cursor-default disabled:opacity-70">
          <span className="mt-0.5 shrink-0 text-muted-foreground">{hit.source_provider ? <ProviderMark provider={hit.source_provider} size="sm" /> : <FileText size={16} aria-hidden="true" />}</span>
          <span className="min-w-0 flex-1">
            <span className="block truncate text-sm font-semibold text-ink">{hit.title}</span>
            <span className="mt-0.5 line-clamp-2 block text-sm text-muted-foreground">{hit.snippet}</span>
            <span className="mt-1 block truncate text-xs text-muted-foreground">{[hit.page_number ? `Página ${hit.page_number}` : null, hit.spaces?.map((space) => space.name).join(", ") || null].filter(Boolean).join(" · ")}</span>
          </span>
        </button>
      </li>;
    })}</ul>}
  </section>;
}
