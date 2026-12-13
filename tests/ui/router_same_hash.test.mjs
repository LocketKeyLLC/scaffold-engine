// §17.2755 (review-1212 clients3-4) — navigating to the page already open re-renders it (the browser
// fires no hashchange for an equal hash), so the Run tab's "Walk me through it" opens the walkthrough.
import { test } from "node:test";
import assert from "node:assert/strict";

const win = new EventTarget();
globalThis.window = win;
globalThis.location = { hash: "#/job/11111111-2222-3333-4444-555555555555/run" };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };

const router = await import("../../app/ui/static/router.js");
const { startAssistFor } = await import("../../app/ui/static/exec_mode.js");

const JOB = "11111111-2222-3333-4444-555555555555";
const renders = [];
router.route("/job/:jobId/:tab", (p) => renders.push(`${p.jobId}/${p.tab}`));
router.start();

test("sameHash ignores the leading # and a trailing slash", () => {
  assert.equal(router.sameHash("#/job/a/run", "/job/a/run/"), true);
  assert.equal(router.sameHash("#/job/a/run", "#/job/a/plan"), false);
  assert.equal(router.sameHash("", "#/"), true);
});

test("navigate to the current hash re-runs the route; another hash just sets it", () => {
  renders.length = 0;
  router.navigate(`/job/${JOB}/run`);
  assert.deepEqual(renders, [`${JOB}/run`], "the open page re-renders");
  router.navigate(`#/job/${JOB}/plan`);
  assert.equal(location.hash, `#/job/${JOB}/plan`);
  assert.equal(renders.length, 1, "a different hash waits for hashchange");
  location.hash = `#/job/${JOB}/run`;
});

test("startAssistFor on the Run tab re-renders it", async () => {
  renders.length = 0;
  const api = { post: async () => ({ session_id: "s1" }) };
  const toasts = [];
  const ok = await startAssistFor(api, JOB, (m) => toasts.push(m));
  assert.equal(ok, true);
  assert.deepEqual(renders, [`${JOB}/run`]);
});
