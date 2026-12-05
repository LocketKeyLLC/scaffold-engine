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
const { errText } = await import("../../app/ui/static/util.js");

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
