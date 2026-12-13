// §17.2726 (review-1212 clients3-23) — the step editor asks before Escape, ✕,
// a click on another step or "Insert a step" discards unsaved edits.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { formSnapshot } = await import("../../app/ui/static/views/plan.js");
const { el } = await import("../../app/ui/static/util.js");

test("formSnapshot changes when any text, select or checkbox changes, and not otherwise", () => {
  const title = el("input", {}); title.value = "Install Jellyfin";
  const prompt = el("textarea", {}); prompt.value = "40 lines of instructions";
  const tool = el("select", {}); tool.value = "LLM";
  const deliv = el("input", { type: "checkbox" }); deliv.type = "checkbox"; deliv.checked = false;
  const dep = el("input", { type: "checkbox" }); dep.type = "checkbox"; dep.checked = true;
  const controls = [title, prompt, tool, deliv, dep];
  const opened = formSnapshot(controls);
  assert.equal(formSnapshot(controls), opened, "untouched form is clean");
  for (const [mutate, undo] of [
    [() => { prompt.value += " (edited)"; }, () => { prompt.value = "40 lines of instructions"; }],
    [() => { tool.value = "CodeGen"; }, () => { tool.value = "LLM"; }],
    [() => { deliv.checked = true; }, () => { deliv.checked = false; }],
    [() => { dep.checked = false; }, () => { dep.checked = true; }],
  ]) {
    mutate();
    assert.notEqual(formSnapshot(controls), opened);
    undo();
    assert.equal(formSnapshot(controls), opened, "typing it back is clean again");
  }
});

test("every way out of the drawer goes through the unsaved-edits guard", () => {
  const src = readFileSync(new URL("../../app/ui/static/views/plan.js", import.meta.url), "utf8");
  assert.match(src, /graph\.onNodeClick\(\(key\) => requestOpen\(byKey\[key\]\)\)/, "another node");
  assert.match(src, /makeClickable\(row, \(\) => requestOpen\(/, "a list row");
  assert.match(src, /onClick: \(\) => requestOpen\(byKey\[k\]\)/, "a dependency link");
  assert.match(src, /guarded\(openInsertDrawer\)\(\)/, "Insert a step from the menu");
  assert.equal((src.match(/drawer-close", text: "✕", "aria-label": "Close editor", onClick: \(\) => requestClose\(\)/g) || []).length, 2, "both ✕ buttons");
  assert.ok(!/drawer-close"[^\n]*onClick: \(\) => closeDrawer\(\)/.test(src), "no ✕ closes without asking");
  assert.match(src, /a\.tagName === "TEXTAREA" && drawer\.contains\(a\)\) return;\s*requestClose\(\);/, "Escape in a textarea does not close; elsewhere it asks");
  assert.match(src, /dirtyCheck = \(\) => formSnapshot\(editControls\) !== opened;/);
  assert.match(src, /dirtyCheck = \(\) => formSnapshot\(insertControls\) !== opened;/);
});
