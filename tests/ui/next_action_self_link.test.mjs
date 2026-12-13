// §17.2725 (review-1212 clients3-19) — a next-action chip that links to the
// page it is on does nothing (an equal hash fires no hashchange); such chips
// are dropped.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { nextActionChips, isSelfLink } = await import("../../app/ui/static/components.js");

const JOB = "11111111-2222-4333-8444-555555555555";
// The shape recovery.py emits on /exec/status for a failed job.
const FAILED_ACTIONS = [
  { action: "retry_node", command: `/exec retry ${JOB} T7`, endpoint: "/exec/retry", method: "POST" },
  { action: "skip_node", command: `/skip ${JOB} T7`, endpoint: "/skip", method: "POST" },
  { action: "view_plan", endpoint: `/jobs/${JOB}`, method: "GET" },
  { action: "delete", endpoint: `/jobs/${JOB}`, method: "DELETE" },
];

test("on the Run tab, Retry/Skip (links to the Run tab) are dropped; other chips stay", () => {
  const row = nextActionChips(FAILED_ACTIONS, { jobId: JOB, limit: 3, here: `#/job/${JOB}/run` });
  const labels = row.children.map((c) => c.textContent);
  assert.deepEqual(labels, ["View plan", "Delete job"]);
});

test("on another surface the same chips are real links", () => {
  const row = nextActionChips(FAILED_ACTIONS, { jobId: JOB, limit: 3, here: `#/job/${JOB}/plan` });
  assert.deepEqual(row.children.map((c) => c.textContent), ["Retry T7", "Skip T7", "Delete job"]);
});

test("isSelfLink compares hashes, ignores a trailing slash, and never matches a call", () => {
  assert.equal(isSelfLink({ kind: "nav", href: `#/job/${JOB}/run` }, `#/job/${JOB}/run/`), true);
  assert.equal(isSelfLink({ kind: "nav", href: `#/job/${JOB}/run` }, `#/job/${JOB}`), false);
  assert.equal(isSelfLink({ kind: "call", endpoint: "/x" }, "#/x"), false);
  assert.equal(isSelfLink({ kind: "nav", href: "#/x" }, ""), false);
});
