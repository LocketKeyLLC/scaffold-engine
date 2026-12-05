// §17.2186 — the run hand-off survives a browser that blocks storage.
//
// job_hub.js's Start button called sessionStorage.setItem outside any try: with
// storage blocked it threw, the click handler died, and the button stayed on
// "Starting…" forever. plan.js's Retry made the same call AFTER the POST had
// succeeded, inside the try — so the catch toasted "Could not retry" for a
// retry that had happened. Both now go through storage.js, which never throws.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { session, handOffAutorun, takeAutorun } = await import("../../app/ui/static/storage.js");

function blocked() {
  const boom = () => { throw new DOMException("blocked", "SecurityError"); };
  return { getItem: boom, setItem: boom, removeItem: boom };
}
function working() {
  const m = new Map();
  return { getItem: (k) => m.get(k) ?? null, setItem: (k, v) => m.set(k, String(v)), removeItem: (k) => m.delete(k) };
}

test("blocked sessionStorage: hand-off reports false and never throws", () => {
  globalThis.sessionStorage = blocked();
  assert.equal(handOffAutorun("job-1"), false);
  assert.equal(takeAutorun("job-1"), false);
  assert.equal(session.get("x", "fb"), "fb");
  assert.equal(session.remove("x"), false);
});

test("working sessionStorage: the hand-off is one-shot and job-scoped", () => {
  globalThis.sessionStorage = working();
  assert.equal(handOffAutorun("job-1"), true);
  assert.equal(takeAutorun("job-2"), false);   // another job's theater ignores it
  assert.equal(takeAutorun("job-1"), true);
  assert.equal(takeAutorun("job-1"), false);   // consumed
});

test("the run hand-off call sites go through storage.js, not bare sessionStorage", () => {
  const offenders = [];
  for (const f of ["job_hub.js", "plan.js", "theater.js"]) {
    const src = readFileSync(new URL(`../../app/ui/static/views/${f}`, import.meta.url), "utf8");
    src.split("\n").forEach((line, i) => {
      if (/sessionStorage\.(get|set|remove)Item\(\s*["']scaffold_autorun/.test(line)) offenders.push(`${f}:${i + 1}`);
    });
  }
  assert.deepEqual(offenders, []);
});
