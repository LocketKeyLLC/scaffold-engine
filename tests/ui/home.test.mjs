// UX overhaul (2026-09-27) — Home rows: the filter model and the row model are pure.
import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, v); }, removeItem(k) { this._m.delete(k); } };
const noopEl = () => ({ appendChild() {}, append() {}, remove() {}, setAttribute() {}, addEventListener() {}, removeEventListener() {},
  querySelector: () => null, querySelectorAll: () => [], classList: { add() {}, remove() {}, toggle() {} }, style: {}, dataset: {}, children: [], insertBefore() {} });
globalThis.document = { createElement: noopEl, createTextNode: noopEl, createDocumentFragment: noopEl, querySelector: () => null, querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {}, body: noopEl(), documentElement: noopEl() };
globalThis.window = { location: { hash: "" }, addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };

const { FILTERS, FILTER_ALIASES, resolveFilter, matchesFilter, rowModel, defaultFilter, pulseModel } = await import("../../app/ui/static/views/home.js");

test("old #/jobs/:filter addresses resolve to the four chips", () => {
  const keys = FILTERS.map(([k]) => k);
  assert.deepEqual(keys, ["active", "needs_you", "done", "all"]);
  for (const [from, to] of Object.entries(FILTER_ALIASES)) assert.ok(keys.includes(to), `${from} → ${to} is not a chip`);
  assert.equal(resolveFilter("attention"), "needs_you");
  assert.equal(resolveFilter("completed"), "done");
  assert.equal(resolveFilter(undefined), "active");
  assert.equal(resolveFilter("garbage"), "active");
});

test("Running is the engine working; Needs you is the operator's queue (§17.2296)", () => {
  const j = (status) => ({ id: "x", status });
  assert.equal(matchesFilter(j("assisted_running"), "active"), true);
  assert.equal(matchesFilter(j("awaiting_confirmation"), "active"), false);
  assert.equal(matchesFilter(j("failed"), "active"), false);
  assert.equal(matchesFilter(j("failed"), "needs_you"), true);
  assert.equal(matchesFilter(j("completed"), "active"), false);
  assert.equal(matchesFilter(j("awaiting_confirmation"), "needs_you"), true);
  assert.equal(matchesFilter(j("assisted_running"), "needs_you"), false);
  assert.equal(matchesFilter(j("cancelled"), "done"), true);
  assert.equal(matchesFilter(j("cancelled"), "all"), true);
});

test("the row model reads the summary fields the inventory requires and names one action", () => {
  const job = { id: "J1", title: "Home lab", status: "assisted_running", node_count: 131,
    created_at: "2026-08-27T20:33:53Z", updated_at: "2026-09-22T22:51:15Z", completed_at: null, parent_job_id: "U1", component_index: 1 };
  const work = { id: "J1", next_actions: [{ action: "next_step", endpoint: "/assist/aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee/next" }] };
  const m = rowModel(job, { work, progress: { completed: 108, total: 131 } });
  assert.equal(m.action.label, "Continue");
  assert.equal(m.action.href, "#/job/J1/run");
  assert.equal(m.sessionId, "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee");
  assert.match(m.hint, /step 109 of 131/);
  assert.equal(m.part, "part 2 of a larger build");
  assert.equal(m.when, "2026-09-22T22:51:15Z");
  const done = rowModel({ id: "J2", status: "completed", completed_at: "2026-09-01T00:00:00Z", updated_at: "2026-09-02T00:00:00Z" });
  assert.equal(done.when, "2026-09-01T00:00:00Z", "a finished job is dated by when it finished");
  assert.equal(done.action.label, "Read output");
});

test("Home opens on Needs you only when nothing is running (§17.2296)", () => {
  const j = (status) => ({ id: status, status });
  assert.equal(defaultFilter([j("failed"), j("awaiting_decision")]), "needs_you");
  assert.equal(defaultFilter([j("failed"), j("running")]), "active");
  assert.equal(defaultFilter([j("completed")]), "active");
  assert.equal(defaultFilter([]), "active");
});

test("the pulse row counts, words health, and drops a tile it could not read (§17.2302)", () => {
  const now = Date.parse("2026-12-11T12:00:00Z");
  const jobs = [
    { id: "a", status: "running" },
    { id: "b", status: "failed" }, { id: "c", status: "awaiting_decision" },
    { id: "d", status: "completed", completed_at: "2026-12-10T00:00:00Z" },
    { id: "e", status: "completed", completed_at: "2026-11-01T00:00:00Z" },
  ];
  const bare = pulseModel({ jobs, now });
  assert.deepEqual(bare.map((t) => [t.key, t.value]), [["running", "1"], ["needs_you", "2"], ["finished", "1"]]);
  const full = pulseModel({ jobs, now,
    health: { status: "healthy", checks: { postgresql: { status: "up" }, redis: { status: "down" } }, warnings: [] },
    machines: { connected: true, paused: false, runner: { name: "pve-runner" }, reach: { state: "ok" } },
    llm: { total_calls: 1000, by_model: [{ failures: 30 }, { failures: 0 }] } });
  const by = Object.fromEntries(full.map((t) => [t.key, t]));
  assert.equal(by.engine.value, "Degraded");
  assert.match(by.engine.sub, /redis down/);
  assert.equal(by.runner.value, "Connected");
  assert.equal(by.models.value, "1,000");
  assert.match(by.models.sub, /30 failed \(3%\)/);
  assert.equal(by.models.accent, "warn");
  const fine = pulseModel({ jobs, now, health: { status: "healthy", warnings: [],
    checks: { calibration: { status: "ok" }, alerts: { status: "pushed" }, embedding_cache: { hits: 0 } } } });
  assert.equal(fine.find((t) => t.key === "engine").value, "Healthy");
  assert.equal(pulseModel({ jobs, now, machines: { paused: true, runner: { name: "r" } } }).find((t) => t.key === "runner").value, "Paused");
  assert.equal(pulseModel({ jobs, now, machines: { runner: null } }).find((t) => t.key === "runner").value, "Not set up");
});

test("the runner tile says what the runner ANSWERED, not that one is saved (§17.2313)", () => {
  const now = Date.parse("2026-12-12T12:00:00Z");
  const tile = (reach) => pulseModel({ jobs: [], now,
    machines: { connected: true, paused: false, runner: { name: "pve-runner" }, reach } }).find((t) => t.key === "runner");
  // live 2026-12-12: a saved row with a rejected token read "Connected" for a week
  const bad = tile({ state: "token_rejected" });
  assert.equal(bad.value, "Refused");
  assert.equal(bad.accent, "err");
  assert.match(bad.sub, /token/);
  assert.equal(tile({ state: "unreachable" }).value, "Unreachable");
  assert.equal(tile({ state: "error" }).value, "Not answering");
  assert.equal(tile(undefined).value, "Checking…");
  assert.notEqual(tile(undefined).accent, "ok");
  const good = tile({ state: "ok" });
  assert.equal(good.value, "Connected");
  assert.equal(good.accent, "ok");
});
