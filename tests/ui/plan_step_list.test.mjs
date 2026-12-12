// §17.2303 — a big plan opens as a list: the view choice and the row model are pure.
import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, v); }, removeItem(k) { this._m.delete(k); } };
const noopEl = () => ({ appendChild() {}, append() {}, remove() {}, setAttribute() {}, addEventListener() {}, removeEventListener() {},
  querySelector: () => null, querySelectorAll: () => [], classList: { add() {}, remove() {}, toggle() {} }, style: {}, dataset: {}, children: [], insertBefore() {} });
globalThis.document = { createElement: noopEl, createElementNS: noopEl, createTextNode: noopEl, createDocumentFragment: noopEl, querySelector: () => null, querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {}, body: noopEl(), documentElement: noopEl() };
globalThis.window = { location: { hash: "" }, addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };

const { defaultPlanView, stepListModel, LIST_THRESHOLD } = await import("../../app/ui/static/views/plan.js");

test("plans over the threshold open as a list; small plans keep the graph", () => {
  assert.equal(defaultPlanView(LIST_THRESHOLD), "graph");
  assert.equal(defaultPlanView(LIST_THRESHOLD + 1), "list");
  assert.equal(defaultPlanView(300), "list");
  assert.equal(defaultPlanView(0), "graph");
});

const nodes = [
  { node_key: "T3", title: "Install Docker", status: "failed", tool: "Shell", depends_on: ["T1", "T2", "T0", "GPU0"], execution_order: 3, failure_reason: "apt lock held" },
  { node_key: "T1", title: "Verify resources", status: "done", tool: "Shell", depends_on: [], execution_order: 1 },
  { node_key: "T2", title: "Expand disk", status: "pending", tool: "LLM", depends_on: ["T1"], execution_order: 2 },
];

test("rows come in execution order with counts per filter", () => {
  const { rows, counts } = stepListModel(nodes);
  assert.deepEqual(rows.map((r) => r.key), ["T1", "T2", "T3"]);
  assert.equal(counts.all, 3);
  assert.equal(counts.failed, 1);
  assert.equal(counts.running, 0);
});

test("a filter and a search narrow the rows; a failed row carries its reason", () => {
  assert.deepEqual(stepListModel(nodes, { filter: "failed" }).rows.map((r) => r.key), ["T3"]);
  assert.deepEqual(stepListModel(nodes, { query: "disk" }).rows.map((r) => r.key), ["T2"]);
  assert.deepEqual(stepListModel(nodes, { query: "t1" }).rows.map((r) => r.key), ["T1"]);
  const t3 = stepListModel(nodes).rows.find((r) => r.key === "T3");
  assert.equal(t3.reason, "apt lock held");
  assert.deepEqual(t3.after, ["T1", "T2", "T0"]);
  assert.equal(t3.moreAfter, 1);
  assert.equal(stepListModel(nodes).rows.find((r) => r.key === "T1").reason, "");
});
