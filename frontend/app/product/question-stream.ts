/** The chat question as Server-Sent Events (POST …/questions/stream): phases first, then the answer. */

export type QuestionPhase = { phase: string; files?: number; passages?: number };
export type SseEvent = { event: string; data: string };

const count = (value: number, one: string, many: string) => `${value} ${value === 1 ? one : many}`;

/** pt-BR text for one phase, or null for a phase this client does not know. */
export function phaseLabel({ phase, files, passages }: QuestionPhase): string | null {
  if (phase === "understanding") return "Entendendo a pergunta…";
  if (phase === "searching") return files ? `Buscando em ${count(files, "arquivo", "arquivos")}…` : "Buscando nos documentos…";
  if (phase === "reading") return passages ? `Lendo ${count(passages, "trecho", "trechos")}…` : "Lendo os documentos…";
  if (phase === "writing") return "Escrevendo a resposta…";
  return null;
}

/** Incremental SSE parser: feed decoded chunks, get the complete events. Comment lines (pings) are dropped. */
export function createSseParser() {
  let buffer = "";
  return (chunk: string): SseEvent[] => {
    buffer += chunk;
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() ?? "";
    const events: SseEvent[] = [];
    for (const block of blocks) {
      let event = "message";
      const data: string[] = [];
      for (const line of block.split(/\r?\n/)) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
      }
      if (data.length) events.push({ event, data: data.join("\n") });
    }
    return events;
  };
}

/** The stream broke after the server accepted the question: it may still be answered, so never resend it. */
export class StreamInterrupted extends Error {
  constructor() {
    super("A conexão caiu antes de a resposta chegar. Confira o histórico de conversas antes de perguntar de novo.");
    this.name = "StreamInterrupted";
  }
}

export type AskOptions<T> = {
  fetch: typeof fetch;
  url: string;
  body: string;
  onPhase: (phase: QuestionPhase) => void;
  /** The plain request; used only when the stream was not accepted. */
  fallback: () => Promise<T>;
  /** Builds the error the plain request would throw for this status and body. */
  toError: (status: number, body: unknown) => Error;
};

export async function askWithPhases<T>({ fetch: send, url, body, onPhase, fallback, toError }: AskOptions<T>): Promise<T> {
  let response: Response;
  try {
    response = await send(url, { method: "POST", credentials: "include", headers: { "Content-Type": "application/json", Accept: "text/event-stream" }, body });
  } catch {
    return fallback();
  }
  // A proxy or server failure: nothing was accepted.
  if (response.status >= 500) return fallback();
  if (response.status === 404 || response.status === 405) {
    // No such route (older API) answers without JSON or with the framework's default detail;
    // any other detail is the route's own refusal, which the plain request would only repeat.
    const data = await response.json().catch(() => null) as { detail?: unknown } | null;
    const detail = data?.detail;
    if (typeof detail !== "string" || detail === "Not Found" || detail === "Method Not Allowed") return fallback();
    throw toError(response.status, data);
  }
  if (!response.ok) throw toError(response.status, await response.json().catch(() => null));
  if (!response.headers.get("content-type")?.startsWith("text/event-stream") || !response.body) return fallback();

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  const parse = createSseParser();
  for (;;) {
    let events: { event: string; data: Record<string, unknown> }[];
    try {
      const { done, value } = await reader.read();
      if (done) break;
      events = parse(decoder.decode(value, { stream: true })).map((item) => ({ event: item.event, data: JSON.parse(item.data) as Record<string, unknown> }));
    } catch {
      break;
    }
    for (const { event, data } of events) {
      if (event === "phase") onPhase(data as QuestionPhase);
      if (event !== "answer" && event !== "error") continue;
      void reader.cancel().catch(() => {});
      if (event === "error") throw toError(Number(data.status), data);
      return data as T;
    }
  }
  throw new StreamInterrupted();
}
