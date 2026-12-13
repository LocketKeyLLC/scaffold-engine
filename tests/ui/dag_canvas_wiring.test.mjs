// §17.2754 (review-1212 clients3-3) — the DAG canvas wires pan/zoom once, and a re-render keeps the
// operator's pan/zoom unless the node set changed.
import { test } from "node:test";
import assert from "node:assert/strict";

function fakeSvgEl() {
  const attrs = new Map();
  return {
    attrs, dataset: {}, children: [],
    classList: { toggle() {}, remove() {}, add() {} },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) ?? null; },
    append(...c) { this.children.push(...c); },
    addEventListener() {},
    set textContent(v) { this._t = v; },
  };
}
globalThis.document = { createElementNS: () => fakeSvgEl() };
globalThis.window = new EventTarget();

const { createGraphCanvas } = await import("../../app/ui/static/views/dag_render.js");

function fakeCanvas() {
  const c = new EventTarget();
  c.clientWidth = 800; c.clientHeight = 600;
  c.classList = { add() {}, remove() {} };
  c.kids = [];
  c.replaceChildren = (...k) => { c.kids = k; };
  c.getBoundingClientRect = () => ({ left: 0, top: 0 });
  return c;
}
const scaleOf = (c) => {
  const g = c.kids[0].children.find((x) => x.getAttribute("transform"));
  return Number(/scale\(([^)]+)\)/.exec(g.getAttribute("transform"))[1]);
};
const wheel = (c, deltaY = -1) => {
  const e = new Event("wheel", { cancelable: true });
  Object.assign(e, { deltaY, clientX: 100, clientY: 100 });
  c.dispatchEvent(e);
};
const nodes = [
  { node_key: "a", depends_on: [], title: "A", status: "completed" },
  { node_key: "b", depends_on: ["a"], title: "B", status: "running" },
  { node_key: "c", depends_on: ["b"], title: "C", status: "pending" },
];

test("three renders then one wheel notch zooms by one notch, not three", () => {
  const c = fakeCanvas();
  const g = createGraphCanvas(c);
  g.render(nodes); g.render(nodes); g.render(nodes);
  const before = scaleOf(c);
  wheel(c);
  const ratio = scaleOf(c) / before;
  assert.ok(Math.abs(ratio - 1.12) < 1e-9, `one notch is 1.12x, got ${ratio}`);
});

test("a poll re-render keeps the operator's zoom; a changed node set re-fits", () => {
  const c = fakeCanvas();
  const g = createGraphCanvas(c);
  g.render(nodes);
  const fitted = scaleOf(c);
  wheel(c); wheel(c);
  const zoomed = scaleOf(c);
  assert.notEqual(zoomed, fitted);
  g.render(nodes.map((n) => ({ ...n, status: "completed" })));   // recolour only
  assert.equal(scaleOf(c), zoomed, "the 4 s poll must not reset the zoom");
  g.render([...nodes, { node_key: "d", depends_on: ["c"], title: "D", status: "pending" }]);
  assert.notEqual(scaleOf(c), zoomed, "a new step re-fits the view");
  g.fit();
  assert.equal(g.layout.maxLayer, 3);
});

test("destroy removes the canvas and window listeners", () => {
  const c = fakeCanvas();
  const g = createGraphCanvas(c);
  g.render(nodes);
  const s = scaleOf(c);
  g.destroy();
  wheel(c);
  assert.equal(scaleOf(c), s);
});
