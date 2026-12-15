// §17.2880 — the SPA's "Build it" sends an Idempotency-Key (§17.2910) on POST /ideate/start: one key per idea,
// reused when the same idea is submitted again (an error, a lost answer), a new one when the idea changes; a 409
// "still running" is retried with the same key after Retry-After and the replay is returned.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const store = new Map();
globalThis.sessionStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: (k) => store.delete(k) };
globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);
globalThis.getSelection = () => ({ rangeCount: 0, isCollapsed: true });
globalThis.window.getSelection = globalThis.getSelection;

const resp = (status, body, headers = {}) => ({ ok: status < 400, status, statusText: `HTTP ${status}`,
  headers: { get: (k) => (k.toLowerCase() === "content-type" ? "application/json" : headers[k.toLowerCase()] ?? null) },
  json: async () => body, text: async () => JSON.stringify(body) });

const starts = [];
let plan = [];   // responses for the next /ideate/start calls, in order
globalThis.fetch = async (url, init) => {
  if (url === "/ideate/start") {
    starts.push({ key: init.headers["Idempotency-Key"], body: JSON.parse(init.body) });
    return plan.shift() ?? resp(200, { job_id: "11111111-1111-1111-1111-111111111111" });
  }
  if (url.startsWith("/meta/domains")) return resp(200, { domains: ["eng"] });
  return resp(404, { detail: "Not Found" });
};

const api = await import("../../app/ui/static/api.js");
const compose = (await import("../../app/ui/static/views/compose.js")).default;

async function settle(btn) {
  for (let i = 0; i < 40 && btn.textContent !== "Build it →"; i++) await new Promise((r) => setTimeout(r, 5));
}

test("one key per idea: an error then a retry reuse it; an edited idea gets a new one", async () => {
  starts.length = 0;
  const container = document.createElement("div");
  document.body.append(container);
  compose(container);
  const idea = container.querySelector("textarea");
  const build = container.querySelectorAll("button").find((b) => b.textContent === "Build it →");
  idea.value = "Stand up a Jellyfin LXC";
  plan = [resp(502, { detail: "bad gateway" })];
  build.click(); await settle(build);
  build.click(); await settle(build);
  assert.equal(starts.length, 2);
  assert.match(starts[0].key, /^spa-[0-9a-f]{32}$/);
  assert.equal(starts[1].key, starts[0].key, "the retry of the same idea reuses the key");

  idea.value = "Stand up a Navidrome LXC";
  build.click(); await settle(build);
  assert.equal(starts.length, 3);
  assert.notEqual(starts[2].key, starts[0].key, "a different idea is a different action");
});

test("a 409 in-flight is retried with the same key after Retry-After, and the replay is returned", async () => {
  starts.length = 0;
  const waits = [];
  plan = [resp(409, { detail: "in flight" }, { "retry-after": "2" }), resp(200, { job_id: "22222222-2222-2222-2222-222222222222" })];
  const out = await api.idempotentPost("/ideate/start", { idea: "x" }, "spa-k1", {}, async (ms) => { waits.push(ms); });
  assert.equal(out.job_id, "22222222-2222-2222-2222-222222222222");
  assert.deepEqual(starts.map((s) => s.key), ["spa-k1", "spa-k1"]);
  assert.deepEqual(waits, [2000]);
});

test("a 409 without Retry-After, or any other error, is not retried", async () => {
  starts.length = 0;
  plan = [resp(409, { detail: "conflict" })];
  await assert.rejects(() => api.idempotentPost("/ideate/start", { idea: "x" }, "spa-k2", {}, async () => {}), (e) => e.status === 409);
  plan = [resp(422, { detail: "same key, different body" })];
  await assert.rejects(() => api.idempotentPost("/ideate/start", { idea: "y" }, "spa-k2", {}, async () => {}), (e) => e.status === 422);
  assert.equal(starts.length, 2);
});

test("newIdempotencyKey needs no secure context (no randomUUID) and is header-safe", () => {
  const ks = new Set(Array.from({ length: 50 }, () => api.newIdempotencyKey()));
  assert.equal(ks.size, 50);
  for (const k of ks) assert.match(k, /^spa-[0-9a-f]{32}$/);
});
