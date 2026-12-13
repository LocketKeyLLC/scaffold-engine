// §17.2733 (review-1212 clients3-21) — modal overlays do not outlive the view
// that opened them.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { askConfirm, askChoice, cancelOpenDialogs } = await import("../../app/ui/static/components.js");
const { closeViewOverlays } = await import("../../app/ui/static/views/assist.js");

test("a view change cancels every open ask dialog and removes its overlay", async () => {
  const a = askConfirm("Apply these changes?", { title: "Plan change" });
  const b = askChoice("Which step?", [{ value: "T1", label: "T1" }, { value: "T2", label: "T2" }]);
  assert.equal(document.body.querySelectorAll(".modal-overlay").length, 2);
  cancelOpenDialogs();
  assert.equal(await a, false, "answered as Cancel");
  assert.equal(await b, null);
  assert.equal(document.body.querySelectorAll(".modal-overlay").length, 0, "nothing left over the next view");
  cancelOpenDialogs();   // idempotent
});

test("closeViewOverlays closes each registered overlay once, even if one throws", () => {
  const set = new Set();
  const closed = [];
  const a = () => { set.delete(a); closed.push("a"); };
  const bad = () => { set.delete(bad); throw new Error("x"); };
  const c = () => { set.delete(c); closed.push("c"); };
  set.add(a); set.add(bad); set.add(c);
  closeViewOverlays(set);
  assert.deepEqual(closed, ["a", "c"]);
  assert.equal(set.size, 0);
});

test("the app cancels dialogs on every view change; assist registers its body overlays and checks disposed", () => {
  const read = (f) => readFileSync(new URL(`../../app/ui/static/${f}`, import.meta.url), "utf8");
  const app = read("app.js");
  const rv = app.slice(app.indexOf("function renderView"), app.indexOf("function renderView") + 400);
  assert.match(rv, /cancelOpenDialogs\(\);/);
  const as = read("views/assist.js");
  assert.match(as, /viewOverlays\.add\(finish\);/, "▶ run approval");
  assert.match(as, /viewOverlays\.add\(closeModal\);/, "plan-change modal");
  assert.match(as, /if \(disposed\) \{ finish\(\); return; \}/);
  assert.match(as, /if \(disposed\) \{ closeModal\(\); return; \}/);
  assert.match(as, /closeViewOverlays\(viewOverlays\);/);
});
