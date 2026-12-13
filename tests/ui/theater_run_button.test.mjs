// §17.2723/§17.2724 (review-1212 clients3-24, clients3-27) — Stop detaches only after
// the cancel is accepted; the idle run button has one derivation (load and
// end of run alike).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { cancelThenDetach, runButtonState } = await import("../../app/ui/static/views/theater.js");

test("a failed cancel keeps the subscriber; an accepted one drops it", async () => {
  const live = new AbortController();
  const bad = await cancelThenDetach(async () => { throw Object.assign(new Error("Job is not running"), { status: 409 }); }, live);
  assert.equal(bad.ok, false);
  assert.equal(bad.error.status, 409);
  assert.equal(live.signal.aborted, false, "the run is still going — keep streaming it");
  const ok = await cancelThenDetach(async () => ({ status: "cancelled" }), live);
  assert.equal(ok.ok, true);
  assert.equal(live.signal.aborted, true);
  assert.equal((await cancelThenDetach(async () => ({}), null)).ok, true, "no subscriber is fine");
});

test("the idle button: mode label, Resume on cancelled, Re-run on failed-only, hidden when nothing is left", () => {
  const pending = { counts: { pending: 3 } };
  assert.deepEqual(runButtonState({ ...pending, job_status: "executing" }, "✦ Start assist"), { text: "✦ Start assist", hidden: false });
  assert.deepEqual(runButtonState({ ...pending, job_status: "executing" }, "▶ Run all"), { text: "▶ Run all", hidden: false });
  assert.deepEqual(runButtonState({ ...pending, job_status: "cancelled" }, "▶ Run all"), { text: "▶ Resume", hidden: false });
  assert.deepEqual(runButtonState({ job_status: "failed", counts: { failed: 1 } }, "▶ Run all"), { text: "▶ Re-run pending", hidden: false });
  assert.equal(runButtonState({ job_status: "completed", counts: { done: 9 } }, "▶ Run all").hidden, true);
  assert.equal(runButtonState(null, "▶ Run all").hidden, true);
});

test("finishRun and loadInitial both use the one derivation; no hard-coded '▶ Run all' remains", () => {
  const src = readFileSync(new URL("../../app/ui/static/views/theater.js", import.meta.url), "utf8");
  const finish = src.slice(src.indexOf("  function finishRun() {"), src.indexOf("  function finishRun() {") + 1400);
  assert.match(finish, /runBtn\.textContent = runLabel\(\);/);
  assert.match(finish, /applyRunButton\(d\);/);
  assert.ok(!/textContent = "▶ Run all"/.test(src), "the label comes from runLabel()");
  assert.match(src, /cancelThenDetach\(\(\) => api\.post\(`\/jobs\/\$\{jobId\}\/cancel`/);
});
