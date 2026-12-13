// §17.2720 (review-1212 clients3-1) — every answer to a parked step names the
// frame it answers, and a 409/428 "the frame moved" re-reads instead of
// running whatever is parked now.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";

globalThis.localStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, v); }, removeItem(k) { this._m.delete(k); } };
globalThis.window = new EventTarget();
globalThis.window.location = { hash: "" };

const { decideBody, frameMoved, postDecide } = await import("../../app/ui/static/decide.js");
const { ApiError } = await import("../../app/ui/static/api.js");

// The shape decision_pause.park_awaiting_decision writes to metadata.awaiting_decision for a run frame.
const RUN_FRAME = { node_key: "T7", kind: "run", frame_id: "f-3c9a1e", runner: "lab", commands: [{ command: "systemctl restart jellyfin" }] };
const YOURS_FRAME = { node_key: "T8", kind: "yours", frame_id: "", options: [{ id: "done" }, { id: "skip" }], walkthrough: "Open the panel." };

test("the body carries the frame_id of the frame on screen, for every choice", () => {
  for (const choice of ["run", "myself", "skip", "redraft"]) {
    const b = decideBody(RUN_FRAME, { choice, note: "  " });
    assert.equal(b.frame_id, "f-3c9a1e", choice);
    assert.equal(b.node_key, "T7");
    assert.equal(b.note, null, "a blank note is null");
  }
  const b = decideBody(RUN_FRAME, { choice: "run", note: " fix the port ", inputs: { PORT: "8096" } });
  assert.deepEqual(b, { node_key: "T7", choice: "run", note: "fix the port", inputs: { PORT: "8096" }, frame_id: "f-3c9a1e" });
  assert.equal(decideBody(YOURS_FRAME, { choice: "done" }).frame_id, null, "a frame with no id sends null");
  assert.deepEqual(decideBody(YOURS_FRAME, { delegate: true }), { node_key: "T8", delegate: true, note: null, inputs: null, frame_id: null });
});

test("postDecide sends that body to /jobs/{id}/decide", async () => {
  let seen;
  globalThis.fetch = async (url, init) => { seen = { url, body: JSON.parse(init.body) }; return { ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => ({ outcome: "ran" }) }; };
  await postDecide("0f8e2a4c-1b3d-4e5f-8a9b-0c1d2e3f4a5b", RUN_FRAME, { choice: "run" });
  assert.equal(seen.url, "/jobs/0f8e2a4c-1b3d-4e5f-8a9b-0c1d2e3f4a5b/decide");
  assert.equal(seen.body.frame_id, "f-3c9a1e");
});

test("frameMoved: 428, and a 409 naming the current frame or a withdrawal — not other refusals", () => {
  assert.equal(frameMoved(new ApiError(428, { error: "frame_id is required", node_key: "T7", frame_id: "f-new" })), true);
  assert.equal(frameMoved(new ApiError(409, { error: "the step's frame changed", frame_id: "f-new", you_approved: "f-old" })), true);
  assert.equal(frameMoved(new ApiError(409, { error: "this question was withdrawn", withdrawn: { why: "redraft" } })), true);
  assert.equal(frameMoved(new ApiError(409, { error: "the machine does not show it done yet", evidence: "x" })), false);
  assert.equal(frameMoved(new ApiError(422, { error: "bad_choice" })), false);
  assert.equal(frameMoved(new ApiError(409, "Job is not waiting")), false);
  assert.equal(frameMoved(new Error("network")), false);
});

test("no view posts /decide except through postDecide (the frame_id cannot be forgotten)", () => {
  const root = new URL("../../app/ui/static/views/", import.meta.url);
  const hits = [];
  for (const f of readdirSync(root).filter((x) => x.endsWith(".js"))) {
    const src = readFileSync(new URL(f, root), "utf8");
    if (/\/decide`/.test(src)) hits.push(f);
  }
  assert.deepEqual(hits, []);
  const plan = readFileSync(new URL("plan.js", root), "utf8");
  assert.match(plan, /postDecide\(jobId, frame,/);
  assert.match(plan, /if \(frameMoved\(e\)\)/);
});
