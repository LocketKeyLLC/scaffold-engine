// §17.3020 — single sign-on in api.js: a key-less browser sends the session's CSRF token (read from the
// scaffold_csrf cookie) on its calls, a stored key always wins, sign-out ends the server session, and the
// "Sign in with <provider>" URL keeps the SPA return path. fetch, localStorage and document.cookie are stubbed.
import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = {
  _m: new Map(),
  getItem(k) { return this._m.get(k) ?? null; },
  setItem(k, v) { this._m.set(k, v); },
  removeItem(k) { this._m.delete(k); },
};
globalThis.document = { cookie: "" };

const api = await import("../../app/ui/static/api.js");

const calls = [];
function ok(body = {}) {
  return { ok: true, status: 200, statusText: "OK", headers: { get: () => "application/json" },
           json: async () => body, text: async () => JSON.stringify(body) };
}

beforeEach(() => {
  calls.length = 0;
  api.setKey("");
  globalThis.document.cookie = "";
  globalThis.fetch = async (url, init = {}) => { calls.push({ url, init }); return ok({ revoked: true }); };
});

test("csrfToken reads only the scaffold_csrf cookie among several", () => {
  globalThis.document.cookie = "theme=dark; scaffold_csrf=tok-123; other_csrf=nope";
  assert.equal(api.csrfToken(), "tok-123");
  globalThis.document.cookie = "theme=dark; xscaffold_csrf=nope";
  assert.equal(api.csrfToken(), "");
});

test("a key-less browser with a session sends X-CSRF-Token on writes and reads", async () => {
  globalThis.document.cookie = "a=1; scaffold_csrf=tok-abc";
  await api.post("/ideate/start", { idea: "x" });
  await api.get("/jobs");
  assert.equal(calls[0].init.headers["X-CSRF-Token"], "tok-abc");
  assert.equal(calls[0].init.headers["X-API-Key"], undefined);
  assert.equal(calls[1].init.headers["X-CSRF-Token"], "tok-abc");
});

test("a stored key wins: no CSRF token is sent with it", async () => {
  globalThis.document.cookie = "scaffold_csrf=tok-abc";
  api.setKey("k-1");
  await api.post("/ideate/start", { idea: "x" });
  assert.equal(calls[0].init.headers["X-API-Key"], "k-1");
  assert.equal(calls[0].init.headers["X-CSRF-Token"], undefined);
});

test("no session cookie: no CSRF header at all", async () => {
  await api.post("/ideate/start", { idea: "x" });
  assert.equal(calls[0].init.headers["X-CSRF-Token"], undefined);
});

test("signOut forgets the key and posts /auth/logout with the session's token", async () => {
  api.setKey("k-2");
  globalThis.document.cookie = "scaffold_csrf=tok-out";
  await api.signOut();
  assert.equal(api.getKey(), "");
  const out = calls.find((c) => c.url === "/auth/logout");
  assert.ok(out, "logout was not called");
  assert.equal(out.init.method, "POST");
  assert.equal(out.init.headers["X-CSRF-Token"], "tok-out");
});

test("signOut survives an unreachable engine", async () => {
  api.setKey("k-3");
  globalThis.fetch = async () => { throw new TypeError("offline"); };
  const warn = console.warn;
  console.warn = () => {};
  try { await api.signOut(); } finally { console.warn = warn; }
  assert.equal(api.getKey(), "");
});

test("ssoLoginUrl carries the SPA return path, encoded", () => {
  assert.equal(api.ssoLoginUrl("/ui/#/jobs"), "/auth/oidc/login?return_to=%2Fui%2F%23%2Fjobs");
  assert.equal(api.ssoLoginUrl(), "/auth/oidc/login?return_to=%2Fui%2F");
});
