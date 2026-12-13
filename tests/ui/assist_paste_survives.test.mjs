// §17.2732 (review-1212 clients3-8) — a paste sent with ✓ Done or 🔧 Fix is
// never lost: it is held like a typed message, and a failed request puts it
// back in the box.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { releaseHeld, transcriptPlan } = await import("../../app/ui/static/views/assist.js");

const PASTE = Array.from({ length: 48 }, (_, i) => `line ${i + 1}: systemctl status jellyfin`).join("\n");

test("a failed submit drops only its own hold and restores the paste into an empty box", () => {
  const typed = { role: "operator", kind: "message", content: "earlier", _pending: true };
  const held = { role: "operator", kind: "submit", content: PASTE, _pending: true };
  const r = releaseHeld([typed, held], held, "", PASTE);
  assert.deepEqual(r.pendingOps, [typed]);
  assert.equal(r.box, PASTE);
  const kept = releaseHeld([held], held, "something new", PASTE);
  assert.equal(kept.box, "something new", "never overwrite what the operator typed since");
  assert.equal(releaseHeld([typed], null, "", PASTE).box, PASTE, "a quiet submit (no hold) still restores");
});

test("while the request runs, a re-render keeps the held paste (it is in pendingOps, not DOM-only)", () => {
  const held = { role: "operator", kind: "submit", content: PASTE, _pending: true };
  const { pending } = transcriptPlan([{ role: "assistant", content: "walkthrough" }], [held]);
  assert.deepEqual(pending, [held]);
  const after = transcriptPlan([{ role: "operator", kind: "submit", content: PASTE }], [held]);
  assert.deepEqual(after.pending, [], "the durable copy retires it");
});

test("✓ Done and 🔧 Fix hold the paste and release it on failure", () => {
  const src = readFileSync(new URL("../../app/ui/static/views/assist.js", import.meta.url), "utf8");
  const sub = src.slice(src.indexOf("async function submitEvidence"), src.indexOf("const st = res?.status;"));
  assert.match(sub, /holdOperator\("submit", output\)/);
  assert.match(sub, /\} catch \(e\) \{\s*releaseOperator\(held, output\);/);
  assert.ok(!/appendBubble\("operator", "submit"/.test(sub), "no DOM-only operator bubble");
  const fix = src.slice(src.indexOf('verb("🔧 Fix error"'), src.indexOf('verb("🔧 Fix error"') + 1200);
  assert.match(fix, /holdOperator\("fix", err\)/);
  assert.match(fix, /catch \(e\) \{\s*releaseOperator\(held, err\);/);
});
