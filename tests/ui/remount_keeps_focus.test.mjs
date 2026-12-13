// §17.2760 (review-1212 clients3-10) — a poll/stream re-render keeps keyboard focus on the same row.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { el, remountKeepingFocus } = await import("../../app/ui/static/util.js");

const rows = (keys) => keys.map((k) => el("div", { "data-key": k, tabindex: "0" },
  el("span", { text: k }), el("a", { href: `#/job/${k}`, text: "Continue" }), el("button", { text: "Retry" }), el("button", { text: "Skip" })));

test("focus on a row moves to the re-rendered row with the same key", () => {
  const list = el("div");
  document.body.append(list);
  remountKeepingFocus(list, ...rows(["j1", "j2", "j3"]));
  list.children[1].focus();
  remountKeepingFocus(list, ...rows(["j0", "j1", "j2", "j3"]));   // a new job arrived on top
  assert.equal(document.activeElement.getAttribute("data-key"), "j2");
  assert.ok(list.contains(document.activeElement), "focus is on the NEW node, inside the list");
});

test("focus on a control inside a row returns to the same control", () => {
  const list = el("div");
  document.body.append(list);
  remountKeepingFocus(list, ...rows(["a", "b", "c"]));
  list.children[2].querySelectorAll("button")[1].focus();   // "Skip" on row c
  remountKeepingFocus(list, ...rows(["c", "b", "a"]));
  const f = document.activeElement;
  assert.equal(f.textContent, "Skip");
  assert.equal(f.parentNode.getAttribute("data-key"), "c");
  assert.ok(list.contains(f));
});

test("focus elsewhere is not stolen; a vanished key leaves focus alone", () => {
  const list = el("div");
  const other = el("input");
  document.body.append(list, other);
  remountKeepingFocus(list, ...rows(["x", "y"]));
  other.focus();
  remountKeepingFocus(list, ...rows(["x", "y"]));
  assert.equal(document.activeElement, other);
  list.children[0].focus();
  remountKeepingFocus(list, ...rows(["y"]));
  assert.ok(!list.contains(document.activeElement));
});

test("Home rows, the theater node list and Preferences re-render through it", () => {
  const read = (f) => readFileSync(new URL(`../../app/ui/static/views/${f}`, import.meta.url), "utf8");
  assert.match(read("home.js"), /remountKeepingFocus\(listEl, \.\.\.visible\.map\(row\)\)/);
  assert.match(read("home.js"), /"data-key": job\.id/);
  const th = read("theater.js");
  assert.match(th.slice(th.indexOf("function renderNodes"), th.indexOf("function showNode")), /remountKeepingFocus\([\s\S]*"data-key": key/);
  assert.match(read("preferences.js"), /remountKeepingFocus\(container/);
});
