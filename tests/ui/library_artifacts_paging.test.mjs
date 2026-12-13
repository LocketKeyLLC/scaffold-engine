// §17.2765 (review-1212 clients3-16) — Library › Artifacts asks the server for completed jobs and pages
// through them, so an older completed job stays reachable behind newer non-completed ones.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
globalThis.window.dispatchEvent = () => true;

const calls = [];
const completed = Array.from({ length: 60 }, (_, i) => ({ id: `00000000-0000-0000-0000-${String(i).padStart(12, "0")}`, title: `Done job ${i}`, status: "completed" }));
globalThis.fetch = (url) => {
  const u = new URL(String(url), "http://h");
  calls.push(u);
  const json = (body) => Promise.resolve({ ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => body });
  if (u.pathname === "/jobs") {
    // the real server filters by status; a recent window of 25 non-completed jobs is what the old client saw
    if (u.searchParams.get("status") !== "completed") return json({ jobs: Array.from({ length: 25 }, (_, i) => ({ id: `r${i}`, status: "running" })), total: 85 });
    const off = Number(u.searchParams.get("offset") || 0), lim = Number(u.searchParams.get("limit"));
    return json({ jobs: completed.slice(off, off + lim), total: completed.length });
  }
  return json({});
};

const library = (await import("../../app/ui/static/views/library.js")).default;
const tick = () => new Promise((r) => setTimeout(r, 0));

test("the job list is the server's completed jobs, with Load more until the total", async () => {
  const container = document.createElement("div");
  document.body.append(container);
  const dispose = library(container, { tab: "artifacts" }, {});
  const artTab = container.querySelectorAll("button").find((b) => /artifact/i.test(b.textContent));
  if (artTab) artTab.click();
  await tick(); await tick();
  const q = calls.filter((u) => u.pathname === "/jobs").at(-1);
  assert.equal(q.searchParams.get("status"), "completed", "the filter runs server-side");
  assert.match(container.textContent, /Done job 0/);
  assert.doesNotMatch(container.textContent, /No completed jobs/);
  const more = container.querySelector("button.lib-more");
  assert.ok(more && !more.classList.contains("hidden"), "a full page offers Load more");
  more.click();
  await tick(); await tick();
  const q2 = calls.filter((u) => u.pathname === "/jobs").at(-1);
  assert.equal(q2.searchParams.get("offset"), "50");
  assert.match(container.textContent, /Done job 59/);
  assert.ok(more.classList.contains("hidden"), "no more pages");
  dispose && dispose();
});
