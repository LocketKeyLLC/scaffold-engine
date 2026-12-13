// §17.2764 (review-1212 clients3-15) — RAG search: Enter during an in-flight search aborts the older
// request, and an older answer that still lands late never renders under the newer query.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
globalThis.CustomEvent = class extends Event { constructor(t, o = {}) { super(t); this.detail = o.detail; } };
globalThis.window.dispatchEvent = () => true;

const pending = [];   // the /rag POSTs, in order
globalThis.fetch = (url, opts = {}) => {
  const json = (body) => ({ ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => body });
  if (String(url).startsWith("/rag") && opts.method === "POST") {
    return new Promise((resolve, reject) => {
      const q = JSON.parse(opts.body).query;
      const entry = { q, signal: opts.signal, answer: (results) => resolve(json({ results })) };
      if (opts.signal) opts.signal.addEventListener("abort", () => { entry.aborted = true; reject(Object.assign(new Error("aborted"), { name: "AbortError" })); });
      pending.push(entry);
    });
  }
  return Promise.resolve(json({}));
};

const { latestRequest } = await import("../../app/ui/static/util.js");
const rag = (await import("../../app/ui/static/views/rag.js")).default;

test("latestRequest: begin() aborts the previous turn and only the newest is current", () => {
  const r = latestRequest();
  const a = r.begin();
  const b = r.begin();
  assert.equal(a.signal.aborted, true);
  assert.equal(a.current(), false);
  assert.equal(b.current(), true);
  r.abort();
  assert.equal(b.signal.aborted, true);
  assert.equal(b.current(), false);
});

test("two Enters: the first search is aborted; its late answer never shows", async () => {
  const container = document.createElement("div");
  document.body.append(container);
  const dispose = rag(container, {}, {});
  const input = container.querySelector("input.rag-query");
  const enter = () => input.dispatchEvent({ type: "keydown", key: "Enter", target: input, preventDefault() {} });
  input.value = "zfs arc size";
  enter();
  input.value = "l2arc tuning";
  enter();
  await new Promise((r) => setTimeout(r, 0));
  assert.equal(pending.length, 2);
  assert.equal(pending[0].aborted, true, "the older request was aborted");
  pending[1].answer([{ title: "L2ARC tuning guide", content: "…", scores: { final: 0.9 } }]);
  pending[0].answer([{ title: "ARC sizing (OLD QUERY)", content: "…", scores: { final: 0.8 } }]);   // late, after abort
  await new Promise((r) => setTimeout(r, 0));
  const box = container.querySelector(".rag-results");
  assert.match(box.textContent, /L2ARC tuning guide/);
  assert.doesNotMatch(box.textContent, /OLD QUERY/);
  dispose();
});
