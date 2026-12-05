// Cache de módulo da edição (GET /meta/edition) + hook. Sem CSS nem imports pesados: testável com node:test.
import { useEffect, useSyncExternalStore } from "react";
import { CLOUD_EDITION, normalizeEdition, type Edition } from "./edition-model.mjs";

type Fetcher = () => Promise<unknown>;
let fetcher: Fetcher | null = null;
let request: Promise<Edition> | null = null;
let fallback: Edition | null = null;
let resolved: Edition | null = null;
const listeners = new Set<() => void>();
const notify = () => listeners.forEach((listener) => listener());
const subscribe = (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; };

/** types-and-api registra o `api()` aqui (evita arrastar o módulo inteiro para quem só precisa da edição). */
export function setEditionFetcher(next: Fetcher) { fetcher = next; }
/** Valor síncrono já resolvido (null até a primeira resposta bem-sucedida). */
export const getResolvedEdition = (): Edition | null => resolved;
/** Só para testes. */
export function resetEditionStore(value: Edition | null = null) { resolved = value; request = null; fallback = null; notify(); }

/** Uma chamada por carga de página. Sucesso fica em cache; falha NÃO (cada montagem tenta de novo) e vale cloud só como fallback transitório. */
export function loadEdition(): Promise<Edition> {
  if (resolved) return Promise.resolve(resolved);
  if (!request) {
    const current = (fetcher ? fetcher() : Promise.reject(new Error("edition fetcher not set"))).then(normalizeEdition);
    request = current;
    current.then((value) => { resolved = value; fallback = null; notify(); }, () => { if (request === current) request = null; fallback = CLOUD_EDITION; notify(); });
  }
  return request.catch(() => CLOUD_EDITION);
}

const snapshot = (): Edition | null => resolved ?? fallback;

/** `null` enquanto carrega; já nasce com o valor resolvido (sem flash por montagem). */
export function useEditionState(): Edition | null {
  const value = useSyncExternalStore(subscribe, snapshot, snapshot);
  useEffect(() => { void loadEdition(); }, []);
  return value;
}
