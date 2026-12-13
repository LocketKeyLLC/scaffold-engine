// §17.2734 (review-1212 clients3-7) — a transcript re-render during a
// streaming turn keeps the live walkthrough bubble and the status/pulse line.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { reattachLive } = await import("../../app/ui/static/views/assist.js");
const { el, mount } = await import("../../app/ui/static/util.js");

test("after a mount() that drops them, the live nodes are back, connected and last", () => {
  const transcript = el("div", {});
  document.body.append(transcript);
  const status = el("div", { class: "msg sys" }, el("span", { class: "status-text", text: "researching…" }));
  const live = el("div", { class: "msg as streaming" }, el("div", { class: "msg-body", text: "## 👉 Do this next" }));
  transcript.append(el("div", { class: "msg op", text: "old turn" }), status, live);
  const turnLive = new Set([status, live]);
  // the scope toggle / rail click / load() path: renderTranscript mounts the durable turns
  mount(transcript, el("div", { class: "msg op", text: "turn 1" }), el("div", { class: "msg as", text: "turn 2" }));
  assert.equal(live.isConnected, false, "precondition: the mount detached them (the bug)");
  reattachLive(transcript, turnLive);
  assert.equal(live.isConnected, true);
  assert.equal(status.isConnected, true);
  assert.deepEqual(transcript.children.slice(-2), [status, live], "rendered last, in order");
  // a later delta writes into the SAME node the operator sees
  live.querySelector(".msg-body").textContent = "## 👉 Do this next\nrun apt update";
  assert.match(transcript.textContent, /run apt update/);
  // a node already in place is not moved
  const before = transcript.children.slice();
  reattachLive(transcript, turnLive);
  assert.deepEqual(transcript.children, before);
});

test("renderTranscript re-attaches; the turn registers and releases its live nodes; status is a polite live region", () => {
  const src = readFileSync(new URL("../../app/ui/static/views/assist.js", import.meta.url), "utf8");
  assert.match(src, /function renderTranscript\(\) \{\s*renderTranscriptBody\(\);\s*reattachLive\(transcript, turnLive\);\s*\}/);
  assert.match(src, /transcript\.append\(statusEl\);\s*turnLive\.add\(statusEl\);/);
  assert.match(src, /transcript\.append\(live\);\s*turnLive\.add\(live\);/);
  assert.match(src, /turnLive\.delete\(statusEl\); statusEl\.remove\(\);/);
  assert.match(src, /if \(live\) turnLive\.delete\(live\);   \/\/ §17\.2734 — ephemeralTail paints it/);
  assert.match(src, /class: "status-text", role: "status", "aria-live": "polite"/);
  const decl = src.indexOf("const turnLive = new Set();");
  assert.ok(decl > 0 && decl < src.indexOf("function renderTranscript()"), "declared before anything can render (no TDZ)");
});
