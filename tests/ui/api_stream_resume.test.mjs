// §17.2134 — api.stream: SSE ids, Last-Event-ID on reconnect, idle watchdog.
import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = {
  _m: new Map(),
  getItem(k) { return this._m.get(k) ?? null; },
  setItem(k, v) { this._m.set(k, v); },
  removeItem(k) { this._m.delete(k); },
};

const api = await import("../../app/ui/static/api.js");

function sseResponse(chunks, { hangAfter = false } = {}) {
  const enc = new TextEncoder();
  let i = 0;
  const body = new ReadableStream({
    pull(controller) {
      if (i < chunks.length) { controller.enqueue(enc.encode(chunks[i++])); return; }
      if (hangAfter) return new Promise(() => {});   // a half-open connection: nothing, ever
      controller.close();
    },
  });
  return { ok: true, status: 200, body, headers: { get: () => "text/event-stream" } };
}

let calls;
beforeEach(() => { calls = []; });

async function collect(it) {
  const out = [];
  for await (const e of it) out.push(e);
  return out;
}

test("every event carries its SSE id; a keepalive comment is not an event", async () => {
  globalThis.fetch = async (path, init) => {
    calls.push({ path, init });
    return sseResponse([
      "id: ab12-1\nevent: node_start\ndata: {\"node_key\": \"T1\"}\n\n",
      ": keepalive\n\n",
      "id: ab12-2\nevent: node_done\ndata: {\"node_key\": \"T1\"}\n\nevent: plain\ndata: x\n\n",
    ]);
  };
  const got = await collect(api.stream("/execute/all", { body: { job_id: "j" } }));
  assert.deepEqual(got.map((e) => [e.event, e.id]), [["node_start", "ab12-1"], ["node_done", "ab12-2"], ["plain", null]]);
  assert.equal(got[0].data.node_key, "T1");
  assert.equal(calls[0].init.headers["Last-Event-ID"], undefined, "a fresh start sends no Last-Event-ID");
});

test("a reconnect sends Last-Event-ID", async () => {
  globalThis.fetch = async (path, init) => { calls.push({ path, init }); return sseResponse([]); };
  await collect(api.stream("/research/runs/r/stream", { method: "GET", lastEventId: "ab12-7" }));
  assert.equal(calls[0].init.headers["Last-Event-ID"], "ab12-7");
  assert.equal(calls[0].init.method, "GET");
});

test("a connection that goes silent trips the idle watchdog instead of hanging", async () => {
  globalThis.fetch = async () => sseResponse(["id: e-1\nevent: node_start\ndata: {}\n\n"], { hangAfter: true });
  const seen = [];
  await assert.rejects(async () => {
    for await (const e of api.stream("/execute/all", { body: {}, idleMs: 30 })) seen.push(e.event);
  }, (e) => e.name === "StreamIdleError");
  assert.deepEqual(seen, ["node_start"]);
});

test("keepalives reset the watchdog: a quiet but live stream is not cut", async () => {
  const enc = new TextEncoder();
  let n = 0;
  const body = new ReadableStream({
    async pull(controller) {
      await new Promise((r) => setTimeout(r, 15));
      n += 1;
      if (n <= 4) controller.enqueue(enc.encode(": keepalive\n\n"));
      else if (n === 5) controller.enqueue(enc.encode("id: e-1\nevent: pipeline_complete\ndata: {}\n\n"));
      else controller.close();
    },
  });
  globalThis.fetch = async () => ({ ok: true, status: 200, body, headers: { get: () => "text/event-stream" } });
  const got = await collect(api.stream("/execute/all", { body: {}, idleMs: 40 }));
  assert.deepEqual(got.map((e) => e.event), ["pipeline_complete"]);
});

test("withIdleTimeout passes a value through and 0 disables it", async () => {
  assert.equal(await api.withIdleTimeout(Promise.resolve(5), 10), 5);
  assert.equal(await api.withIdleTimeout(Promise.resolve(6), 0), 6);
});
