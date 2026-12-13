// §17.2767 (review-1212 clients3-25) — only "ok" is connected. Every runner reach state the server can
// send has words in the SPA's one map, and no surface says "connected" for an older helper.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { REACH_STATES, reachInfo } = await import("../../app/ui/static/vocab.js");
const { reachLine } = await import("../../app/ui/static/views/machines.js");
const { runnerHeading } = await import("../../app/ui/static/views/assist.js");
const { pulseModel } = await import("../../app/ui/static/views/home.js");

const py = readFileSync(new URL("../../app/modules/runner_reach.py", import.meta.url), "utf8");
const block = (name) => py.slice(py.indexOf(`${name} = {`), py.indexOf("}", py.indexOf(`${name} = {`)));
const serverStates = new Set([...block("STATES").matchAll(/:\s*"(\w+)"/g)].map((m) => m[1]).concat(["error"]));

test("every state runner_reach can send is in vocab.REACH_STATES, and only ok is ok", () => {
  assert.ok(serverStates.size >= 5, `parsed ${[...serverStates]}`);
  for (const st of serverStates) assert.ok(REACH_STATES[st], `no SPA words for server state ${st}`);
  assert.deepEqual(Object.entries(REACH_STATES).filter(([, v]) => v.ok).map(([k]) => k), ["ok"]);
  assert.ok(serverStates.has("stale_helper"), "stale_helper is its own state, not ok");
  assert.equal(reachInfo({ state: "checking" }), null);
  assert.equal(reachInfo({ state: "constructor" }), null);
});

const runner = { name: "lab-runner", endpoint: "http://10.9.8.7:8790/mcp/" };
const now = Date.parse("2026-12-12T12:00:00Z");
const stale = { state: "stale_helper", class: "stale_helper", checked_at: "2026-12-12T11:59:40Z",
  detail: "the helper running there is version 21 and the engine ships version 23" };

test("Machines: after a reload an older helper still reads as one, with the probe's detail", () => {
  const line = reachLine({ connected: true, runner, reach: stale }, now);
  assert.doesNotMatch(line.text, /^connected/);
  assert.match(line.text, /older helper/);
  assert.match(line.text, /version 21/);
  assert.equal(line.warn, true);
  const nr = reachLine({ connected: true, runner, reach: { state: "not_runner", detail: "it lists no tools" } }, now);
  assert.match(nr.text, /something else is on that port/);
  assert.equal(nr.warn, true);
});

test("the walkthrough's runner block and the Home tile do not say connected for an older helper", () => {
  const h = runnerHeading({ connected: true, reach: stale });
  assert.doesNotMatch(h.title, /connected/);
  assert.match(h.problem, /older helper/i);
  const tile = pulseModel({ jobs: [{ id: "j", status: "running" }], machines: { runner, reach: stale }, now }).find((t) => t.key === "runner");
  assert.ok(tile, "the runner tile renders");
  assert.notEqual(tile.value, "Connected");
  assert.equal(tile.accent, "warn");
  const okTile = pulseModel({ jobs: [{ id: "j", status: "running" }], machines: { runner, reach: { state: "ok" } }, now }).find((t) => t.key === "runner");
  assert.equal(okTile.value, "Connected");
  assert.equal(okTile.accent, "ok");
});
