import assert from "node:assert/strict";
import { test } from "node:test";
import { StreamInterrupted, askWithPhases, createSseParser, phaseLabel } from "../app/product/question-stream.ts";

const sse = (...chunks) => new Response(new ReadableStream({
  start(controller) {
    const encoder = new TextEncoder();
    for (const chunk of chunks) controller.enqueue(typeof chunk === "string" ? encoder.encode(chunk) : chunk);
    controller.close();
  },
}), { headers: { "content-type": "text/event-stream; charset=utf-8" } });
const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

function run(send) {
  const seen = { sends: 0, fallbacks: 0, phases: [] };
  const promise = askWithPhases({
    fetch: async (url, init) => { seen.sends += 1; seen.init = init; return send(); },
    url: "/api/x/questions/stream",
    body: "{}",
    onPhase: (phase) => seen.phases.push(phase.phase),
    fallback: async () => { seen.fallbacks += 1; return { answer: "plain" }; },
    toError: (status, body) => Object.assign(new Error(body?.detail ?? "erro"), { status, body }),
  });
  return { seen, promise };
}

test("parser joins split chunks and ignores pings", () => {
  const parse = createSseParser();
  assert.deepEqual(parse(": ping\n\nevent: pha"), []);
  assert.deepEqual(parse('se\ndata: {"a":1}\r\n\r\nevent: answer\ndata: {}'), [{ event: "phase", data: '{"a":1}' }]);
  assert.deepEqual(parse("\n\n"), [{ event: "answer", data: "{}" }]);
});

test("reports phases in order and returns the answer, even with a character split between chunks", async () => {
  const bytes = new TextEncoder().encode('event: answer\ndata: {"answer":"ação"}\n\n');
  const cut = bytes.indexOf(0xc3) + 1;
  const { seen, promise } = run(() => sse(
    'event: phase\ndata: {"phase":"understanding"}\n\n', ": ping\n\n",
    'event: phase\ndata: {"phase":"writing"}\n\n', bytes.slice(0, cut), bytes.slice(cut),
  ));
  assert.deepEqual(await promise, { answer: "ação" });
  assert.deepEqual(seen.phases, ["understanding", "writing"]);
  assert.equal(seen.fallbacks, 0);
  assert.equal(seen.init.method, "POST");
  assert.equal(seen.init.credentials, "include");
});

for (const [name, send] of [
  ["fetch throws", () => { throw new TypeError("offline"); }],
  ["404 of a missing route", () => json(404, { detail: "Not Found" })],
  ["405 of a missing route", () => json(405, { detail: "Method Not Allowed" })],
  ["404 that is not JSON", () => new Response("<html>404</html>", { status: 404, headers: { "content-type": "text/html" } })],
  ["502", () => json(502, {})],
  ["not an event stream", () => json(200, {})],
]) {
  test(`falls back once when the stream is not accepted: ${name}`, async () => {
    const { seen, promise } = run(send);
    assert.deepEqual(await promise, { answer: "plain" });
    assert.deepEqual([seen.sends, seen.fallbacks], [1, 1]);
  });
}

for (const status of [401, 402, 403, 422, 429]) {
  test(`HTTP ${status} is the error itself, without a second request`, async () => {
    const { seen, promise } = run(() => json(status, { detail: "não" }));
    await assert.rejects(promise, (error) => error.status === status);
    assert.equal(seen.fallbacks, 0);
  });
}

test("a 404 from the API itself is the error, without a second request", async () => {
  const { seen, promise } = run(() => json(404, { detail: "space not found" }));
  await assert.rejects(promise, (error) => error.status === 404 && error.message === "space not found");
  assert.equal(seen.fallbacks, 0);
});

test("an error event becomes the same error as the plain route, without resending", async () => {
  const { seen, promise } = run(() => sse('event: error\ndata: {"status":429,"detail":"limite","code":"usage_limit"}\n\n'));
  await assert.rejects(promise, (error) => error.status === 429 && error.body.code === "usage_limit");
  assert.equal(seen.fallbacks, 0);
});

for (const [name, send] of [
  ["ends without an answer", () => sse('event: phase\ndata: {"phase":"searching"}\n\n')],
  ["fails while reading", () => new Response(new ReadableStream({ pull(controller) { controller.error(new TypeError("reset")); } }), { headers: { "content-type": "text/event-stream" } })],
  ["sends a broken event", () => sse("event: answer\ndata: {\n\n")],
]) {
  test(`an accepted stream that ${name} is never resent`, async () => {
    const { seen, promise } = run(send);
    await assert.rejects(promise, StreamInterrupted);
    assert.deepEqual([seen.sends, seen.fallbacks], [1, 0]);
  });
}

test("phase labels", () => {
  assert.equal(phaseLabel({ phase: "searching", files: 1 }), "Buscando em 1 arquivo…");
  assert.equal(phaseLabel({ phase: "searching" }), "Buscando nos documentos…");
  assert.equal(phaseLabel({ phase: "reading", passages: 8 }), "Lendo 8 trechos…");
  assert.equal(phaseLabel({ phase: "other" }), null);
});
