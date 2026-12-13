// §17.2729/§17.2730 (review-1212 clients3-29, clients3-30) — #/assist/:id is
// a cancellable forwarder only; the unreachable picker/start copies are gone.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
globalThis.location = { hash: "#/assist/s1" };
globalThis.window.location = globalThis.location;

const JOB = "0f8e2a4c-1b3d-4e5f-8a9b-0c1d2e3f4a5b";
let release = null;
let seenSignal = null;
globalThis.fetch = (url, init) => new Promise((resolve, reject) => {
  seenSignal = init && init.signal;
  if (seenSignal) seenSignal.addEventListener("abort", () => reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
  release = () => resolve({ ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ id: "s1", job_id: JOB }) });
});

const assist = (await import("../../app/ui/static/views/assist.js")).default;

test("leaving before GET /assist/{id} answers cancels it: no hash change, nothing mounted", async () => {
  const container = document.createElement("div");
  const before = container;
  const dispose = assist(container, { sessionId: "s1" });
  assert.match(container.textContent, /Opening the walkthrough/);
  location.hash = "#/";                 // the operator clicked Home
  dispose();
  assert.equal(seenSignal && seenSignal.aborted, true, "the GET is aborted");
  release && release();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(location.hash, "#/", "not yanked to the job's Run page");
  assert.ok(!/error|Could not/i.test(before.textContent), "no error card mounted into the outlet");
});

test("staying forwards to the job's Run stage", async () => {
  const container = document.createElement("div");
  location.hash = "#/assist/s1";
  assist(container, { sessionId: "s1" });
  release();
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(location.hash, `#/job/${JOB}/run`);
});

test("the dead picker and approvals list are gone", () => {
  const read = (f) => readFileSync(new URL(`../../app/ui/static/views/${f}`, import.meta.url), "utf8");
  const a = read("assist.js");
  assert.ok(!/function renderPicker|\/assist\/start"/.test(a), "assist.js keeps no picker or its own /assist/start");
  const ap = read("approvals.js");
  assert.ok(!/export default|function renderList/.test(ap), "approvals.js has no unreachable list view");
});
