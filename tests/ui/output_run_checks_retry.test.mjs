// §17.2766 (review-1212 clients3-17) — "Run checks now" is usable again after a failed run.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
globalThis.window.dispatchEvent = () => true;
globalThis.CustomEvent = class extends Event { constructor(t, o = {}) { super(t); this.detail = o.detail; } };

let runs = 0;
globalThis.fetch = (url, opts = {}) => {
  const res = (status, body) => Promise.resolve({ ok: status < 400, status, statusText: "x", headers: { get: () => "application/json" }, json: async () => body });
  if (String(url).endsWith("/keep_checking/run")) { runs++; return runs === 1 ? res(503, { detail: "runner unreachable" }) : res(200, { checks: 2, every_hours: 0, last_result: { held: 2, failed: [] } }); }
  if (String(url).endsWith("/keep_checking")) return res(200, { checks: 2, every_hours: 0 });
  return res(200, {});
};
const tick = () => new Promise((r) => setTimeout(r, 0));
const { keepCheckingCard } = await import("../../app/ui/static/views/output.js");

test("a failed run re-enables the button; the retry runs", async () => {
  const card = keepCheckingCard("11111111-2222-3333-4444-555555555555");
  document.body.append(card);
  await tick(); await tick();
  const btn = card.querySelectorAll("button").find((b) => /Run checks now/.test(b.textContent));
  assert.equal(btn.disabled, false);
  btn.click();
  await tick(); await tick(); await tick();
  assert.equal(runs, 1);
  assert.equal(btn.disabled, false, "the failed run must not leave the button disabled");
  assert.equal(btn.textContent, "Run checks now");
  btn.click();
  await tick(); await tick(); await tick();
  assert.equal(runs, 2);
});
