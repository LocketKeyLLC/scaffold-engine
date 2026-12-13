// §17.2731 (review-1212 clients3-22) — arrowing through the step picker does
// not move the session: the select only chooses, Go (or Enter) jumps.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { pickerCanGo } = await import("../../app/ui/static/views/assist.js");

test("Go is offered only for a different step", () => {
  assert.equal(pickerCanGo("T4", "T3"), true);
  assert.equal(pickerCanGo("T3", "T3"), false);
  assert.equal(pickerCanGo("", "T3"), false);
});

test("the select's change handler never posts /step/goto; Go and Enter do", () => {
  const src = readFileSync(new URL("../../app/ui/static/views/assist.js", import.meta.url), "utf8");
  const body = src.slice(src.indexOf("function renderStepPicker"), src.indexOf("// §17.1160 — the Follow rail."));
  assert.match(body, /sel\.addEventListener\("change", syncGo\);/);
  assert.ok(!/sel\.addEventListener\("change", async/.test(body), "no navigation on change");
  assert.match(body, /if \(ev\.key === "Enter"\) \{ ev\.preventDefault\(\); go\(\); \}/);
  assert.match(body, /goBtn\.addEventListener\("click", \(\) => go\(\)\);/);
  const goFn = body.slice(body.indexOf("async function go()"));
  assert.match(goFn, /\/step\/goto/);
});
