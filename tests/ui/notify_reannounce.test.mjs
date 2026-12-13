// §17.2756 (review-1212 clients3-5) — a job that needs the operator a second time calls them back a
// second time; a transition seen while the tab was focused does not burn the next notice.
import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { _m: new Map([["scaffold_notify_enabled", "1"]]), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, v); }, removeItem(k) { this._m.delete(k); } };
globalThis.document = { hidden: false, title: "", addEventListener() {} };
const sent = [];
class FakeNotification {
  constructor(title, opts) { sent.push({ title, ...opts }); }
  close() {}
}
FakeNotification.permission = "granted";
globalThis.window = { Notification: FakeNotification, addEventListener() {}, focus() {} };
globalThis.Notification = FakeNotification;
globalThis.location = { hash: "" };

const notify = await import("../../app/ui/static/notify.js");
const base = { count: 1, label: "needs your decision", title: "Job — needs your decision", body: "b", href: "#/job/j1" };

test("a transition seen on a focused tab does not burn the key", () => {
  document.hidden = false;
  assert.equal(notify.announce({ ...base, key: "j1:theater:100:run finished" }), false);
  document.hidden = true;
  assert.equal(notify.announce({ ...base, key: "j1:theater:100:run finished" }), true);
  assert.equal(notify.announce({ ...base, key: "j1:theater:100:run finished" }), false, "the same run replayed stays silent");
  assert.equal(notify.announce({ ...base, key: "j1:theater:101:run finished" }), true, "the next run announces");
});

test("an unkeyed announce (the poller's own transition detector) fires every time", () => {
  document.hidden = true;
  sent.length = 0;
  assert.equal(notify.announce({ ...base, key: null }), true);
  assert.equal(notify.announce({ ...base, key: null }), true);
  assert.equal(sent.length, 2);
  assert.equal(sent[1].tag, "#/job/j1");
  assert.equal(sent[1].renotify, true, "a same-tag replacement must alert again");
});

test("the attention poller announces unkeyed (its seen-map is the transition detector)", async () => {
  const fs = await import("node:fs");
  const src = fs.readFileSync(new URL("../../app/ui/static/app.js", import.meta.url), "utf8");
  const call = src.slice(src.indexOf("notify.announce({"), src.indexOf("notify.announce({") + 200);
  assert.match(call, /key:\s*null/);
});
