// §17.2295/§17.2305 — Knowledge › Search: the corpus summary and the dedup badge are pure.
import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, v); }, removeItem(k) { this._m.delete(k); } };
const mk = () => ({ appendChild() {}, append() {}, remove() {}, setAttribute() {}, addEventListener() {}, removeEventListener() {},
  querySelector: () => null, querySelectorAll: () => [], classList: { add() {}, remove() {}, toggle() {} }, style: {}, dataset: {}, children: [], insertBefore() {} });
globalThis.document = { createElement: mk, createTextNode: mk, createDocumentFragment: mk, querySelector: () => null, querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {}, body: mk(), documentElement: mk() };
globalThis.window = { location: { hash: "" }, addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };

const { corpusSummary } = await import("../../app/ui/static/views/rag.js");

test("the corpus summary sorts domains, merges tag case/spacing, drops format tags", () => {
  const s = corpusSummary({ total_entries: 11167, domains: { llm: 406, eng: 10345 },
    tags: { zfs: 3036, ZFS: 522, prose: 1187, github_repo: 2002, "module parameter": 234, module_parameter: 10, "module-parameter": 114, l2arc: 430 } });
  assert.equal(s.total, 11167);
  assert.deepEqual(s.domains.map(([d]) => d), ["eng", "llm"]);
  assert.deepEqual(s.topics, [["zfs", 3558], ["l2arc", 430], ["module-parameter", 358]]);
});

test("no stats → no summary (the card is omitted, not a 0)", () => {
  assert.equal(corpusSummary(null), null);
  assert.equal(corpusSummary({}), null);
});
