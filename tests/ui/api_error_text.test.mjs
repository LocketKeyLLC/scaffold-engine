// §17.2185 — an ApiError's `detail` is always a readable STRING.
//
// FastAPI's error `detail` can be a 422 validation LIST or a dict (18 routes
// raise dict details), and the /v1 OpenAI surface answers {"error": {...}}.
// parseError used to hand those objects to every caller, which template-
// stringed them into "[object Object]" (compose.js, errorPanel, ~60 toasts).
// The structured payload stays reachable as `e.data` for the callers that
// branch on it (theater.js / plan.js / assist.js).
import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = {
  _m: new Map(),
  getItem(k) { return this._m.get(k) ?? null; },
  setItem(k, v) { this._m.set(k, v); },
  removeItem(k) { this._m.delete(k); },
};

const api = await import("../../app/ui/static/api.js");
const { errText, errWithHint } = await import("../../app/ui/static/util.js");
import { readFileSync, readdirSync } from "node:fs";

function jsonResp(status, body) {
  return {
    ok: false, status, statusText: `HTTP ${status}`,
    headers: { get: () => "application/json" },
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}

beforeEach(() => { globalThis.fetch = undefined; });

async function errorOf(body, status = 400) {
  globalThis.fetch = async () => jsonResp(status, body);
  try { await api.post("/x", {}); } catch (e) { return e; }
  throw new Error("expected a throw");
}

test("a 422 validation list becomes readable text, not [object Object]", async () => {
  const e = await errorOf({ detail: [
    { loc: ["body", "idea"], msg: "Field required", type: "missing" },
    { loc: ["body", "quick"], msg: "Input should be a valid boolean", type: "bool_parsing" },
  ] }, 422);
  assert.equal(typeof e.detail, "string");
  assert.ok(e.detail.includes("idea: Field required"), e.detail);
  assert.ok(e.detail.includes("quick: Input should be a valid boolean"), e.detail);
  assert.ok(!`${e.detail}`.includes("[object Object]"));
  assert.equal(e.message, e.detail);
  assert.ok(Array.isArray(e.data));
});

test("a dict detail surfaces its error/message and keeps the payload in e.data", async () => {
  const e = await errorOf({ detail: { error: "the machine does not show it done yet", evidence: "x" } }, 409);
  assert.equal(e.detail, "the machine does not show it done yet");
  assert.equal(e.data.evidence, "x");
  const e2 = await errorOf({ detail: { error_code: "must_claim_first", message: "claim the step first" } }, 409);
  assert.equal(e2.detail, "claim the step first");
  assert.equal(e2.data.error_code, "must_claim_first");
});

test("an OpenAI-shaped {error:{message}} body is readable", async () => {
  const e = await errorOf({ error: { message: "model not found", type: "invalid_request_error" } }, 404);
  assert.equal(e.detail, "model not found");
});

test("a plain string detail is unchanged", async () => {
  const e = await errorOf({ detail: "Job not found" }, 404);
  assert.equal(e.detail, "Job not found");
  assert.equal(e.data, "Job not found");
});

test("errText reads any thrown thing", () => {
  assert.equal(errText(new Error("boom")), "boom");
  assert.equal(errText("plain"), "plain");
  assert.equal(errText({ detail: [{ loc: ["query", "limit"], msg: "too big" }] }), "limit: too big");
  assert.equal(errText({ detail: { unknown: 1 } }), '{"unknown":1}');
  assert.equal(errText(null), "Unexpected error");
});

// §17.2718 (review-1212 clients3-26) — the server's hint reaches the toast.
test("a {error, hint} detail exposes e.hint, and errWithHint shows both", async () => {
  const e = await errorOf({ detail: { error: "no write channel on this runner", hint: "re-run the runner install with --write-allow" } }, 409);
  assert.equal(e.detail, "no write channel on this runner");
  assert.equal(e.hint, "re-run the runner install with --write-allow");
  assert.equal(errWithHint(e), "no write channel on this runner — re-run the runner install with --write-allow");
  const plain = await errorOf({ detail: "Job not found" }, 404);
  assert.equal(plain.hint, "");
  assert.equal(errWithHint(plain), "Job not found");
  const list = await errorOf({ detail: [{ loc: ["body", "x"], msg: "bad" }] }, 422);
  assert.equal(list.hint, "");
  assert.equal(errWithHint(new Error("boom")), "boom");
});

// The structural half: nothing in the SPA reads a property off an ApiError's
// `detail` any more (it is a string since §17.2185 — e.detail.hint is undefined).
test("no SPA source reads a property off an error's .detail", () => {
  const root = new URL("../../app/ui/static/", import.meta.url);
  const files = [...readdirSync(root).filter((f) => f.endsWith(".js")),
    ...readdirSync(new URL("views/", root)).filter((f) => f.endsWith(".js")).map((f) => `views/${f}`)];
  const BAD = /\b(e|err|error|ex|exc)\??\.detail\??\.(?!length\b)\w+/g;
  const hits = [];
  for (const f of files) {
    const src = readFileSync(new URL(f, root), "utf8");
    for (const m of src.matchAll(BAD)) hits.push(`${f}: ${m[0]}`);
  }
  assert.deepEqual(hits, []);
  // the pattern bites on the shape that hid the hint
  assert.equal([..."toast(e.detail?.error || e.message); x(err.detail.hint)".matchAll(BAD)].length, 2);
});
