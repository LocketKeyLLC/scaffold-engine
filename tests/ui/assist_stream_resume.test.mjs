// §17.2735 (review-1212 clients-4) — the assist turn stream has the shared
// idle watchdog, and a re-attach after a drop resumes after the last frame id
// and continues the same bubble instead of replaying into a second copy.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { resumeFrom } = await import("../../app/ui/static/views/assist.js");
const api = await import("../../app/ui/static/api.js");
const theater = await import("../../app/ui/static/views/theater.js");
const research = await import("../../app/ui/static/views/research.js");

const RUN = "5d1c2b3a-0000-4000-8000-00000000abcd";

test("a dropped turn is continued only by a tail of the same run", () => {
  const carry = { live: {}, liveBody: {}, acc: "## 👉 Do this next\n", lastEventId: `${RUN}:7` };
  assert.equal(resumeFrom(carry, RUN), carry);
  assert.equal(resumeFrom(carry, "another-run"), null, "a different run replays from the start");
  assert.equal(resumeFrom({ ...carry, lastEventId: null }, RUN), null, "no id seen → full replay");
  assert.equal(resumeFrom(null, RUN), null);
  assert.equal(resumeFrom(carry, null), null);
});

test("one watchdog value for every live view", () => {
  assert.equal(api.STREAM_IDLE_MS, 45000);
  assert.equal(theater.STREAM_IDLE_MS, api.STREAM_IDLE_MS);
  assert.equal(research.STREAM_IDLE_MS, api.STREAM_IDLE_MS);
});

test("both assist streams run the watchdog; an idle drop re-attaches and carries the turn", () => {
  const src = readFileSync(new URL("../../app/ui/static/views/assist.js", import.meta.url), "utf8");
  const body = src.slice(src.indexOf("async function runTurnStream"), src.indexOf("async function maybeResumeActiveTurn"));
  assert.match(body, /\/tail`, \{ method: "GET", signal: abort\.signal, idleMs: api\.STREAM_IDLE_MS, lastEventId: lastId \}/);
  assert.match(body, /signal: abort\.signal, idleMs: api\.STREAM_IDLE_MS,\s*\}\]/);
  assert.match(body, /if \(id\) lastId = id;/);
  assert.match(body, /else if \(e\.name !== "StreamIdleError"\) toast/, "an idle drop is not an error toast");
  assert.match(body, /droppedTurn = \{ live, liveBody, acc, lastEventId: lastId \};/);
  const resume = src.slice(src.indexOf("async function maybeResumeActiveTurn"), src.indexOf("async function sendMessage"));
  assert.match(resume, /await runTurnStream\(null, act\.run_id, carry\);/);
});
