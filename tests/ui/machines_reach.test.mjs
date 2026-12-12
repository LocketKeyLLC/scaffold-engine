// §17.2313 — the Machines status line comes from what the runner answered (d.reach).
import { test } from "node:test";
import assert from "node:assert/strict";
import { reachLine, ago } from "../../app/ui/static/views/machines.js";

const now = Date.parse("2026-12-12T12:00:00Z");
const runner = { name: "pve-runner", endpoint: "http://10.0.0.5:8790/mcp/" };

test("a saved runner that refuses the token is NOT shown connected", () => {
  const line = reachLine({ connected: true, paused: false, runner,
    reach: { state: "token_rejected", checked_at: "2026-12-12T11:59:30Z" } }, now);
  assert.doesNotMatch(line.text, /^connected/);
  assert.match(line.text, /refused the engine's token/);
  assert.match(line.text, /asked just now/);
  assert.equal(line.warn, true);
});

test("connected only when it answered", () => {
  const line = reachLine({ connected: true, runner, reach: { state: "ok", checked_at: "2026-12-12T11:57:00Z" } }, now);
  assert.match(line.text, /^connected — pve-runner at .* answered \(asked 3 min ago\)/);
  assert.equal(line.warn, false);
});

test("unreachable carries the probe's detail; paused and unset keep their words", () => {
  const u = reachLine({ connected: true, runner, reach: { state: "unreachable", detail: "port 8790 times out" } }, now);
  assert.match(u.text, /is not answering: port 8790 times out/);
  assert.equal(u.warn, true);
  assert.match(reachLine({ paused: true, runner, reach: { state: "paused" } }, now).text, /^paused/);
  assert.equal(reachLine({ runner: null }, now).text, "no machine connected yet");
  assert.match(reachLine({ connected: true, runner }, now).text, /checking whether it answers/);
});

test("ago words a timestamp", () => {
  assert.equal(ago("2026-12-12T09:00:00Z", now), "3 h ago");
  assert.equal(ago("", now), "");
});

test("the walkthrough's runner block does not say connected over a refusal", async () => {
  const { runnerHeading } = await import("../../app/ui/static/views/assist.js");
  assert.equal(runnerHeading({ connected: true, reach: { state: "ok" } }).title, "⚡ Local runner — connected");
  const bad = runnerHeading({ connected: true, reach: { state: "token_rejected" } });
  assert.doesNotMatch(bad.title, /connected/);
  assert.match(bad.problem, /token/);
  assert.doesNotMatch(runnerHeading({ connected: true }).title, /connected/);
});
