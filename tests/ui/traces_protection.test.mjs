// §17.3191 — Settings › Traces says whether the tracing UI (Phoenix) is protected, where to sign in, and shows the
// admin password once on request. The fetch stub answers with app/routers/tracing.py's response models.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
globalThis.window.dispatchEvent = () => true;
globalThis.CustomEvent = globalThis.CustomEvent || class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } };
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { clipboard: { writeText: async () => {} } } });

const PW = "made-up-phoenix-admin-pw-3191";
const PROTECTED = { exporting: true, phoenix: true, reachable: true, protected: true, key_set: true, key_accepted: true,
  sign_in_url: "http://127.0.0.1:6006", admin_email: "admin@localhost", password_available: true,
  summary: "Phoenix is protected: it asks for a sign-in, and the engine's traces arrive with its own key." };
let STATUS = PROTECTED;
let calls = [];
const json = (status, body) => Promise.resolve({
  ok: status < 400, status, statusText: String(status),
  headers: { get: (h) => (String(h).toLowerCase() === "content-type" ? "application/json" : null) },
  json: async () => body, text: async () => JSON.stringify(body),
});
globalThis.fetch = (url, init = {}) => {
  const u = new URL(String(url), "http://h");
  calls.push({ method: init.method || "GET", path: u.pathname });
  if (u.pathname === "/admin/tracing") return json(200, STATUS);
  if (u.pathname === "/admin/tracing/phoenix-password") return json(200, { email: "admin@localhost", password: PW });
  if (u.pathname === "/jobs") return json(200, { jobs: [] });
  return json(404, { detail: "not stubbed" });
};

const traces = await import("../../app/ui/static/views/traces.js");
const tick = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 0)); };

test("tracingView: open, unreachable, keyless and protected are told apart", () => {
  const v = (over) => traces.tracingView({ ...PROTECTED, ...over });
  assert.deepEqual([v({}).tone, v({ protected: false }).tone, v({ reachable: false }).tone, v({ key_set: false }).tone,
    v({ key_accepted: false }).tone, v({ exporting: false }).tone], ["ok", "err", "warn", "warn", "warn", ""]);
  assert.match(v({ protected: false }).headline, /open to anyone/);
});

test("Settings › Traces shows the state and where to sign in; the password is shown once, on request", async () => {
  const c = document.createElement("div");
  document.body.append(c);
  const dispose = traces.default(c, {}, { embedded: true });
  await tick();
  assert.match(c.textContent, /Phoenix \(tracing UI\) is protected/);
  assert.match(c.textContent, /Sign in at http:\/\/127\.0\.0\.1:6006 on the engine's own computer, as admin@localhost/);
  assert.ok(!c.textContent.includes(PW), "the password is not on the page before it is asked for");
  const btn = c.querySelectorAll("button").find((b) => /Show the Phoenix password/.test(b.textContent));
  btn.click();
  await tick();
  assert.deepEqual(calls.filter((x) => x.path === "/admin/tracing/phoenix-password").map((x) => x.method), ["POST"]);
  const box = document.body.querySelector("div.modal-card").querySelector("input");
  assert.equal(box.value, PW);
  document.body.querySelector("div.modal-card").querySelectorAll("button").find((b) => /stored it/.test(b.textContent)).click();
  await tick();
  assert.equal(box.value, "", "the dialog forgets it");
  dispose();
});

test("an open Phoenix offers no password and says how to protect it", async () => {
  STATUS = { ...PROTECTED, protected: false, summary: "Phoenix is OPEN: anyone who can reach it reads every model prompt and answer. Run make deploy (it turns Phoenix's sign-in on by itself) or make phoenix-auth." };
  const c = document.createElement("div");
  document.body.append(c);
  const dispose = traces.default(c, {}, { embedded: true });
  await tick();
  assert.match(c.textContent, /open to anyone/);
  assert.match(c.textContent, /make deploy/);
  assert.ok(!c.querySelectorAll("button").some((b) => /Show the Phoenix password/.test(b.textContent)));
  dispose();
  STATUS = PROTECTED;
});
