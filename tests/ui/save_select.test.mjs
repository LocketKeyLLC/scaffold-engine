// §17.2719 (review-1212 clients3-18) — a settings <select> whose save fails
// shows the value the server still holds, not the operator's unsaved pick.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { saveSelect } = await import("../../app/ui/static/components.js");
const { ApiError } = await import("../../app/ui/static/api.js");

function harness(initial) {
  const sel = { value: initial };
  let confirmed = initial;
  const toasts = [];
  const show = (st) => { confirmed = st.level; sel.value = st.level; };
  return { sel, show, toasts, confirmed: () => confirmed, toastFn: (m, k) => toasts.push([k, m]) };
}

test("a failed save puts the last confirmed value back and says why (with the hint)", async () => {
  const h = harness("off");
  h.sel.value = "allowlisted";                       // the operator's pick
  const ok = await saveSelect(h.sel, h.confirmed, async () => {
    throw new ApiError(403, { error: "admin only", hint: "sign in as the admin" }, null);
  }, h.show, { toastFn: h.toastFn });
  assert.equal(ok, false);
  assert.equal(h.sel.value, "off", "the select shows what the server holds");
  assert.deepEqual(h.toasts, [["err", "Could not change it: admin only — sign in as the admin"]]);
});

test("a successful save keeps the new value and confirms it for the next failure", async () => {
  const h = harness("off");
  h.sel.value = "reads";
  assert.equal(await saveSelect(h.sel, h.confirmed, async (v) => ({ level: v }), h.show, { toastFn: h.toastFn }), true);
  assert.equal(h.sel.value, "reads");
  h.sel.value = "allowlisted";
  await saveSelect(h.sel, h.confirmed, async () => { throw new Error("network down"); }, h.show, { toastFn: h.toastFn });
  assert.equal(h.sel.value, "reads", "reverts to the value confirmed by the last successful save");
  assert.deepEqual(h.toasts.map((t) => t[0]), ["ok", "err"]);
});

test("the two settings selects that used to keep an unsaved pick go through saveSelect", async () => {
  const { readFileSync } = await import("node:fs");
  const read = (f) => readFileSync(new URL(`../../app/ui/static/views/${f}`, import.meta.url), "utf8");
  assert.match(read("theater.js"), /autoSel\.addEventListener\("change", \(\) => saveSelect\(autoSel,/);
  assert.match(read("output.js"), /sel\.addEventListener\("change", \(\) => saveSelect\(sel,/);
});

test("with nothing confirmed yet, a failure leaves the select alone", async () => {
  const sel = { value: "reads" };
  await saveSelect(sel, () => null, async () => { throw new Error("x"); }, () => {}, { toastFn: () => {} });
  assert.equal(sel.value, "reads");
});
