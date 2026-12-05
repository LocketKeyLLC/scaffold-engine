// §17.1117 (ledger U-8) — the liveness dot's state thresholds are the ones the help panel quotes.
// §17.2199 — counted in MISSED PULSES (the server reports in every 10 s while a turn runs), not seconds of
// silence picked by feel; a long turn that keeps reporting in stays green.
import { test } from "node:test";
import assert from "node:assert/strict";

const { pulseState, missedPulses, PULSE_EVERY_MS, PULSE_QUIET_MS, PULSE_STALE_MS, ASSIST_HELP } =
  await import("../../app/ui/static/views/assist.js");

test("live → grey after 3 missed pulses → red after 6", () => {
  assert.equal(PULSE_EVERY_MS, 10000);
  assert.equal(pulseState(0), "live");
  assert.equal(pulseState(PULSE_QUIET_MS - 1), "live");
  assert.equal(pulseState(PULSE_QUIET_MS), "quiet");
  assert.equal(pulseState(PULSE_STALE_MS - 1), "quiet");
  assert.equal(pulseState(PULSE_STALE_MS), "stale");
  assert.equal(pulseState(-5), "live");
  assert.equal(missedPulses(PULSE_QUIET_MS), 3);
  assert.equal(missedPulses(PULSE_STALE_MS), 6);
  assert.equal(missedPulses(PULSE_EVERY_MS), 0);      // one interval of quiet is a pulse on its way
  // a healthy two-minute turn: a pulse every 10 s means the quiet never passes one interval
  for (let t = 0; t <= 180000; t += 1000) assert.equal(pulseState(t % PULSE_EVERY_MS), "live");
});

test("the help panel quotes the same thresholds and no longer counts elapsed time", () => {
  const entry = ASSIST_HELP.behaviors.find((b) => b.title === "The status line above the box");
  assert.ok(entry);
  assert.match(entry.plain, /every 10 seconds/);
  assert.match(entry.plain, /grey after 3 missed reports/);
  assert.match(entry.plain, /red after 6/);
  assert.doesNotMatch(entry.plain, /45 seconds|two minutes —/);
  assert.equal(PULSE_QUIET_MS, 35000); assert.equal(PULSE_STALE_MS, 65000);
});
