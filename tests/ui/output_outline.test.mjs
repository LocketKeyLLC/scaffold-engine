// §17.2304 — the Output contents column: the outline matches what mdToHtml renders.
import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, v); }, removeItem(k) { this._m.delete(k); } };
const noopEl = () => ({ appendChild() {}, append() {}, remove() {}, setAttribute() {}, addEventListener() {}, removeEventListener() {},
  querySelector: () => null, querySelectorAll: () => [], classList: { add() {}, remove() {}, toggle() {} }, style: {}, dataset: {}, children: [], insertBefore() {} });
globalThis.document = { createElement: noopEl, createTextNode: noopEl, createDocumentFragment: noopEl, querySelector: () => null, querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {}, body: noopEl(), documentElement: noopEl() };
globalThis.window = { location: { hash: "" }, addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };

const { outlineOf } = await import("../../app/ui/static/views/output.js");
const { mdToHtml } = await import("../../app/ui/static/util.js");

test("the outline skips fenced code and has one entry per rendered h1–h3", () => {
  const md = "# Title\n\nText\n\n## Setup **now**\n\n```bash\n# not a heading\n## nor this\n```\n\n### Step `one`\n\n#### too deep\n\n## End\n\n### /tmp/in_vm_110.sh";
  const outline = outlineOf(md);
  assert.deepEqual(outline, [
    { level: 1, text: "Title" }, { level: 2, text: "Setup now" }, { level: 3, text: "Step one" }, { level: 2, text: "End" }, { level: 3, text: "/tmp/in_vm_110.sh" },
  ]);
  const rendered = (mdToHtml(md).match(/<h[123]>/g) || []).length;
  assert.equal(rendered, outline.length);
});
