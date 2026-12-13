// §17.2758 (review-1212 clients3-9) — a clickable row does not swallow Enter/Space meant for the link or
// button inside it. §17.2759 (clients3-28) — a destructive confirm opens with focus on Cancel.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { makeClickable, askConfirm, cancelOpenDialogs } = await import("../../app/ui/static/components.js");
const { el } = await import("../../app/ui/static/util.js");

function key(k, target) {
  return { type: "keydown", key: k, target, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
}

test("Enter/Space on the row activates it; Enter on an inner link or chip is left to that control", () => {
  const link = el("a", { href: "#/job/x/run", text: "Continue →" });
  const chip = el("button", { text: "Retry" });
  const row = el("div", { class: "row" }, el("span", { text: "Job" }), link, chip);
  const hits = [];
  makeClickable(row, () => hits.push("row"), { role: "link" });
  for (const k of ["Enter", " "]) {
    const onRow = key(k, row);
    row.dispatchEvent(onRow);
    assert.equal(onRow.defaultPrevented, true);
  }
  assert.deepEqual(hits, ["row", "row"]);
  for (const target of [link, chip]) {
    for (const k of ["Enter", " "]) {
      const ev = key(k, target);
      row.dispatchEvent(ev);    // bubbled up from the inner control
      assert.equal(ev.defaultPrevented, false, `${k} on ${target.tagName} must keep its default action`);
    }
  }
  assert.equal(hits.length, 2, "the row handler did not run for inner controls");
});

test("a destructive confirm focuses Cancel; a plain confirm does not", async () => {
  const p = askConfirm("Stop the run?", { title: "Stop it?", confirmText: "Stop it", cancelText: "Keep running", danger: true });
  assert.equal(document.activeElement && document.activeElement.textContent, "Keep running");
  cancelOpenDialogs();
  assert.equal(await p, false);
  const q = askConfirm("Apply?", { confirmText: "Apply", cancelText: "Not now" });
  assert.notEqual(document.activeElement && document.activeElement.textContent, "Not now");
  cancelOpenDialogs();
  await q;
});
