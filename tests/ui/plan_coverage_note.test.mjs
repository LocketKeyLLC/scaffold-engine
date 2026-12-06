// §17.2256 — the plan view says what the coverage critic left for the operator (job.metadata.plan_coverage): a brief
// requirement no step covers, a step it added, or that the check did not run. Nothing when there is nothing to say.
import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, v); }, removeItem(k) { this._m.delete(k); } };
const noopEl = () => ({ appendChild() {}, append() {}, remove() {}, setAttribute() {}, addEventListener() {}, removeEventListener() {},
  querySelector: () => null, querySelectorAll: () => [], classList: { add() {}, remove() {}, toggle() {} }, style: {}, dataset: {}, children: [], insertBefore() {} });
globalThis.document = { createElement: noopEl, createTextNode: noopEl, createDocumentFragment: noopEl, querySelector: () => null, querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {}, body: noopEl(), documentElement: noopEl() };
globalThis.window = { location: { hash: "" }, addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };

const { coverageNotes } = await import("../../app/ui/static/views/plan.js");

test("open gaps and added steps are each named", () => {
  const notes = coverageNotes({ metadata: { plan_coverage: { ran: true,
    open: [{ requirement: "Show turnover" }, { requirement: "Show drawdown" }],
    added: [{ repaired_by: "COV1", requirement: "Display the full audit trail" }] } } });
  assert.equal(notes.length, 3);
  assert.match(notes[0], /No step covers “Show turnover”/);
  assert.match(notes[1], /No step covers “Show drawdown”/);
  assert.match(notes[2], /^COV1 was added: no planned step covered “Display the full audit trail”/);
});

test("a check that did not run says so", () => {
  const [n] = coverageNotes({ metadata: { plan_coverage: { ran: false, error: "timed out after 240s" } } });
  assert.match(n, /not checked against what you asked for \(timed out after 240s\)/);
});

test("nothing to say: no record, or every requirement covered", () => {
  assert.deepEqual(coverageNotes(null), []);
  assert.deepEqual(coverageNotes({ metadata: {} }), []);
  assert.deepEqual(coverageNotes({ metadata: { plan_coverage: { ran: true, open: [], added: [] } } }), []);
});
