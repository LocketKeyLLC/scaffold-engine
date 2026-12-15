// §17.2940 — /health gives its per-dependency detail only to a caller holding a key, so the SPA's health()
// must send X-API-Key whenever one is stored, and a key change must not serve the previous key's memoized answer.
import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = {
  _m: new Map(),
  getItem(k) { return this._m.get(k) ?? null; },
  setItem(k, v) { this._m.set(k, v); },
  removeItem(k) { this._m.delete(k); },
};

const api = await import("../../app/ui/static/api.js");

function recorder() {
  const seen = [];
  globalThis.fetch = async (url, opts = {}) => {
    const headers = (opts && opts.headers) || {};
    seen.push({ url, key: headers["X-API-Key"] ?? null });
    const keyed = !!headers["X-API-Key"];
    return { ok: true, status: 200, json: async () => ({ status: "healthy", detail: keyed ? "full" : "liveness",
      checks: keyed ? { postgresql: { status: "up" }, ollama: { status: "up" } } : {} }) };
  };
  return seen;
}

test("health() sends the stored key and gets the detail", async () => {
  api.setKey("made-up-key-1");
  const seen = recorder();
  const h = await api.health();
  assert.deepEqual(seen.map((s) => [s.url, s.key]), [["/health", "made-up-key-1"]]);
  assert.equal(h.detail, "full");
  assert.deepEqual(Object.keys(h.checks), ["postgresql", "ollama"]);
});

test("without a key, health() sends none (the liveness body)", async () => {
  api.setKey("");
  const seen = recorder();
  const h = await api.health();
  assert.deepEqual(seen.map((s) => s.key), [null]);
  assert.equal(h.detail, "liveness");
});

test("setting a key drops the memoized key-less answer", async () => {
  api.setKey("");
  const seen = recorder();
  await api.health();
  api.setKey("made-up-key-2");
  const h = await api.health();
  assert.deepEqual(seen.map((s) => s.key), [null, "made-up-key-2"], "the second read must go out with the new key");
  assert.equal(h.detail, "full");
});
