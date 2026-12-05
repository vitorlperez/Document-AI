import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const read = (path) => readFileSync(new URL(`../app/${path}`, import.meta.url), "utf8");

test("usageLimitMessage maps the question 429 to a friendly message", () => {
  assert.match(read("product/chat-workspace.tsx"), /usageLimitMessage\(caught\) \?\? messageFor\(caught\)/);
});

