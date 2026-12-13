// §17.2763 (review-1212 clients3-14) — a failed reply to an awaiting_reply pause keeps the box, the
// text and a way to retry; the box hides only once the reply is accepted.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
globalThis.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const { el } = await import("../../app/ui/static/util.js");
const { submitReply } = await import("../../app/ui/static/views/research.js");

function ui(text) {
  const box = el("div", { class: "research-reply" });
  const input = el("input");
  input.value = text;
  const send = el("button", { text: "Send" });
  const errEl = el("div", { class: "reply-err hidden" });
  return { box, input, send, errEl };
}

test("in flight: input and Send are disabled; a second Enter sends nothing", async () => {
  const u = ui("use the 2024 data");
  let calls = 0;
  let release;
  const p = submitReply(u, () => { calls++; return new Promise((r) => { release = r; }); });
  assert.equal(u.input.disabled, true);
  assert.equal(u.send.disabled, true);
  assert.equal(await submitReply(u, () => { calls++; }), null, "a double submit is refused");
  release({ run_id: "r1" });
  assert.deepEqual(await p, { run_id: "r1" });
  assert.equal(calls, 1);
  assert.ok(u.box.classList.contains("hidden"), "accepted → the box hides");
});

test("a failed send keeps the box and the text, re-enables Send and says why", async () => {
  const u = ui("only peer-reviewed sources");
  const res = await submitReply(u, async () => { throw Object.assign(new Error("x"), { detail: "session expired" }); });
  assert.equal(res, null);
  assert.ok(!u.box.classList.contains("hidden"), "the box stays");
  assert.equal(u.input.value, "only peer-reviewed sources");
  assert.equal(u.input.disabled, false);
  assert.equal(u.send.disabled, false);
  assert.ok(!u.errEl.classList.contains("hidden"));
  assert.match(u.errEl.textContent, /session expired/);
  // …and the retry works
  const again = await submitReply(u, async (t) => ({ run_id: "r2", t }));
  assert.equal(again.t, "only peer-reviewed sources");
  assert.ok(u.errEl.classList.contains("hidden"));
  assert.ok(u.box.classList.contains("hidden"));
});

test("an empty reply sends nothing", async () => {
  const u = ui("   ");
  let calls = 0;
  assert.equal(await submitReply(u, () => { calls++; }), null);
  assert.equal(calls, 0);
});
