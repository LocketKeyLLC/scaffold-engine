// §17.2714 (review-1212 clients-15) — a malformed hash segment is "no route"
// (notFound), never a URIError out of dispatch; job-id params must be UUIDs.
import { test } from "node:test";
import assert from "node:assert/strict";

const { route, matchRoute, decodeParam } = await import("../../app/ui/static/router.js");

const JOB = "0f8e2a4c-1b3d-4e5f-8a9b-0c1d2e3f4a5b";
route("/job/:jobId", () => {});
route("/job/:jobId/:tab", () => {});
route("/knowledge/:tab/:sessionId", () => {});

test("a malformed percent-escape does not throw — the route simply does not match", () => {
  for (const bad of ["/job/abc%E0", `/job/${JOB}/%`, "/knowledge/research/%E0%A4%A"]) {
    assert.doesNotThrow(() => matchRoute(bad), bad);
    assert.equal(matchRoute(bad), null, bad);
  }
});

test("well-formed paths still match and decode", () => {
  const m = matchRoute(`/job/${JOB}/run`);
  assert.equal(m.params.jobId, JOB);
  assert.equal(m.params.tab, "run");
  assert.equal(matchRoute("/knowledge/research/a%20b").params.sessionId, "a b");
});

test("a job id that is not a UUID is refused at the router", () => {
  assert.equal(matchRoute("/job/..%2F..%2Fadmin"), null);
  assert.equal(matchRoute("/job/not-a-job/run"), null);
  assert.equal(decodeParam("jobId", JOB), JOB);
  assert.equal(decodeParam("jobId", "x"), null);
  assert.equal(decodeParam("tab", "plan"), "plan", "non-id params are free text");
});
