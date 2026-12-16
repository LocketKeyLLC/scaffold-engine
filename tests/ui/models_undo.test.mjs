// §17.3090–3093 — undo in the web UI: Settings › Models lists the recent model change-sets (GET /models/changes)
// with an Undo per eligible change; every undo (history row or a Set/Reset toast) runs a dry run first, confirms
// with each role's current → restored value, then POSTs the real undo naming that change_set_id. A 409 drift names
// each drifted role (expected vs current); a profile's change says to turn the profile off. Admin only.
//
// The fetch stub answers with the server's real shapes (app/modules/model_overrides._change_set_dict and the
// /models/undo route's {message, drifted, change_set} 409 detail).
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
globalThis.window.dispatchEvent = () => true;
globalThis.CustomEvent = globalThis.CustomEvent || class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } };

const CS_ROLE = "11111111-1111-4111-8111-111111111111";
const CS_RESET = "22222222-2222-4222-8222-222222222222";
const CS_PROFILE = "33333333-3333-4333-8333-333333333333";
const CS_NEW = "44444444-4444-4444-8444-444444444444";
const CS_UNDO = "55555555-5555-4555-8555-555555555555";

const HISTORY = [
  { id: CS_ROLE, created_at: "2026-12-15T10:00:00+00:00", actor: "alice", scope: "role", undo_of: null, undoable: true,
    changes: { model_planner: { before: null, after: { model: "qwen3:8b", provider: "ollama" } } } },
  { id: CS_RESET, created_at: "2026-12-14T10:00:00+00:00", actor: "bob", scope: "roles-reset", undo_of: null, undoable: true,
    changes: {
      model_coder: { before: { model: "gpt-x", provider: "openai" }, after: null },
      model_triage: { before: { model: "tiny:1b", provider: null }, after: null },
    } },
  { id: CS_PROFILE, created_at: "2026-12-13T10:00:00+00:00", actor: "alice", scope: "profile", undo_of: null, undoable: false,
    changes: { model_planner: { before: null, after: { model: "fast:3b", provider: "ollama" } } } },
];

const ROLES = { roles: [
  { role: "model_planner", model: "qwen3:8b", provider: "ollama", source: "override", env_default: "base:7b", switchable: true },
  { role: "model_embedder_pipeline", model: "embed:1", provider: "ollama", source: "env", env_default: "embed:1", switchable: false },
] };
const CONNS = { providers: ["ollama", "openai"], default_provider: "ollama", connections: [] };

let calls = [];
let undoAnswer = null;   // (body) => [status, json]
const json = (status, body) => Promise.resolve({
  ok: status < 400, status, statusText: String(status),
  headers: { get: (h) => (String(h).toLowerCase() === "content-type" ? "application/json" : null) },
  json: async () => body, text: async () => JSON.stringify(body),
});
globalThis.fetch = (url, init = {}) => {
  const u = new URL(String(url), "http://h");
  const method = init.method || "GET";
  const body = init.body ? JSON.parse(init.body) : null;
  calls.push({ method, path: u.pathname, query: u.searchParams, body });
  if (u.pathname === "/auth/whoami") return json(200, globalThis.__whoami);
  if (u.pathname === "/models/roles" && method === "GET") return json(200, ROLES);
  if (u.pathname === "/models/connections") return json(200, CONNS);
  if (u.pathname === "/models/changes") return json(200, { changes: HISTORY });
  if (u.pathname === "/models/available") return json(200, { reachable: true, models: ["qwen3:8b"] });
  if (u.pathname === "/models/roles/model_planner" && method === "PUT") return json(200, { ...ROLES.roles[0], change_set_id: CS_NEW });
  if (u.pathname === "/models/undo") { const [s, j] = undoAnswer(body); return json(s, j); }
  if (u.pathname === "/config/profile" && method === "DELETE") return json(200, { active: null });
  return json(200, {});
};

const api = await import("../../app/ui/static/api.js");
const modelsMod = await import("../../app/ui/static/views/models.js");
const models = modelsMod.default;
const tick = async (n = 4) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 0)); };
const byText = (root, re) => root.querySelectorAll("button").find((b) => re.test(b.textContent));
const undoCalls = () => calls.filter((c) => c.path === "/models/undo");

/** The real dry-run/undo success shape: {undone, restore, change_set, dry_run}. */
function okUndo(target, restore) {
  return (body) => [200, { undone: target, restore, dry_run: !!body.dry_run,
    change_set: body.dry_run ? null : { id: CS_UNDO, scope: "undo", undo_of: target.id }, roles: ROLES.roles }];
}

async function mountView(opts = {}) {
  // drop the last view and any dialog it left; keep the toast host (components.js caches it)
  for (const n of [...document.body.children]) if (!n.classList.contains("toast-host")) n.remove();
  calls = [];
  const c = document.createElement("div");
  document.body.append(c);
  const dispose = models(c, {}, { embedded: true, undoWindowMs: 40, ...opts });
  await tick(6);
  return { c, dispose };
}

test("the history lists each change: who, the scope, each role before → after; Undo only where undoable", async () => {
  const { c, dispose } = await mountView();
  const q = calls.find((x) => x.path === "/models/changes");
  assert.ok(q, "the admin view reads GET /models/changes");
  assert.equal(q.query.get("limit"), String(modelsMod.HISTORY_LIMIT));
  const txt = c.textContent;
  assert.match(txt, /Recent model changes/);
  assert.match(txt, /planner: env default → ollama\/qwen3:8b/);
  assert.match(txt, /coder: openai\/gpt-x → env default/);
  assert.match(txt, /triage: tiny:1b → env default/);
  assert.match(txt, /alice/);
  assert.match(txt, /bob/);
  const rows = c.querySelectorAll("li.model-change");
  assert.equal(rows.length, 3);
  const undoBtns = rows.map((r) => r.querySelectorAll("button").find((b) => b.textContent === "Undo") || null);
  assert.ok(undoBtns[0] && undoBtns[1], "role and roles-reset change-sets offer Undo");
  assert.equal(undoBtns[2], null, "a profile's change-set offers no Undo");
  assert.match(rows[2].textContent, /turning the profile off/);
  dispose();
});

test("Undo: dry run first, the confirm lists current → restored per role, then the real undo names change_set_id", async () => {
  const { c, dispose } = await mountView();
  undoAnswer = okUndo(HISTORY[1], { model_coder: { model: "gpt-x", provider: "openai" }, model_triage: { model: "tiny:1b", provider: null } });
  const row = c.querySelectorAll("li.model-change")[1];
  byText(row, /^Undo$/).click();
  await tick();
  assert.equal(undoCalls().length, 1);
  assert.deepEqual(undoCalls()[0].body, { change_set_id: CS_RESET, dry_run: true }, "the dry run goes first");
  const dialog = document.body.querySelector("div.modal-card");
  assert.ok(dialog, "a confirm dialog opens");
  assert.equal(dialog.getAttribute("role"), "dialog");
  assert.equal(dialog.getAttribute("aria-label"), "Undo this model change?");
  assert.match(dialog.textContent, /coder: env default → openai\/gpt-x/);
  assert.match(dialog.textContent, /triage: env default → tiny:1b/);
  byText(dialog, /Undo it/).click();
  await tick(6);
  assert.equal(undoCalls().length, 2);
  assert.deepEqual(undoCalls()[1].body, { change_set_id: CS_RESET }, "the real undo names the change-set, no dry_run");
  const t = document.body.querySelector("div.toast");
  assert.match(t.textContent, /2 roles restored/);
  assert.ok(calls.filter((x) => x.path === "/models/changes").length >= 2, "the list reloads after the undo");
  dispose();
});

test("cancel at the confirm sends no undo", async () => {
  const { c, dispose } = await mountView();
  undoAnswer = okUndo(HISTORY[0], { model_planner: null });
  byText(c.querySelectorAll("li.model-change")[0], /^Undo$/).click();
  await tick();
  byText(document.body.querySelector("div.modal-card"), /Cancel/).click();
  await tick();
  assert.equal(undoCalls().length, 1, "only the dry run");
  dispose();
});

test("a 409 drift names each drifted role with its expected and current value", async () => {
  const { c, dispose } = await mountView();
  undoAnswer = () => [409, { detail: {
    message: "the model roles changed after that change-set; undo refused for: model_coder, model_triage",
    drifted: { model_coder: { expected: null, current: { model: "big:70b", provider: "ollama" } },
               model_triage: { expected: null, current: { model: "tiny:2b", provider: null } } },
    change_set: HISTORY[1] } }];
  byText(c.querySelectorAll("li.model-change")[1], /^Undo$/).click();
  await tick(6);
  assert.equal(document.body.querySelector("div.modal-card"), null, "no confirm opens for a refused dry run");
  const panel = c.querySelector("div.model-undo-msg");
  assert.equal(panel.hidden, false);
  assert.equal(panel.getAttribute("role"), "alert");
  assert.match(panel.textContent, /changed after that change/);
  assert.match(panel.textContent, /coder: expected env default, now ollama\/big:70b/);
  assert.match(panel.textContent, /triage: expected env default, now tiny:2b/);
  dispose();
});

test("a drift between the dry run and the confirm is rendered too (the real undo's 409)", async () => {
  const { c, dispose } = await mountView();
  undoAnswer = (body) => body.dry_run ? okUndo(HISTORY[0], { model_planner: null })(body)
    : [409, { detail: { message: "the model roles changed after that change-set; undo refused for: model_planner",
                        drifted: { model_planner: { expected: { model: "qwen3:8b", provider: "ollama" }, current: null } },
                        change_set: HISTORY[0] } }];
  byText(c.querySelectorAll("li.model-change")[0], /^Undo$/).click();
  await tick();
  byText(document.body.querySelector("div.modal-card"), /Undo it/).click();
  await tick(6);
  assert.match(c.querySelector("div.model-undo-msg").textContent, /planner: expected ollama\/qwen3:8b, now env default/);
  dispose();
});

test("a profile's 409 says to turn the profile off, and offers it", async () => {
  const { c, dispose } = await mountView();
  undoAnswer = () => [409, { detail: {
    message: `change-set ${CS_PROFILE} (profile) cannot be undone — turn the profile off with \`/model profile off\``,
    drifted: {}, change_set: HISTORY[2] } }];
  // classified from the real ApiError the client builds from the server's 409
  const ref = modelsMod.undoRefusal(await api.post("/models/undo", { change_set_id: CS_PROFILE }).catch((e) => e));
  assert.equal(ref.kind, "profile");
  // and through the view (an undo of a profile change named by id lands here)
  byText(c.querySelectorAll("li.model-change")[0], /^Undo$/).click();
  await tick(6);
  const panel = c.querySelector("div.model-undo-msg");
  assert.match(panel.textContent, /came from a profile/);
  assert.match(panel.textContent, /turning the profile off/);
  const off = byText(panel, /Turn the profile off/);
  assert.ok(off, "the refusal offers the way back");
  assert.equal(off.getAttribute("aria-label"), "Turn the active model profile off");
  off.click();
  await tick();
  byText(document.body.querySelector("div.modal-card"), /Turn it off/).click();
  await tick(6);
  assert.ok(calls.some((x) => x.path === "/config/profile" && x.method === "DELETE"));
  dispose();
});

test("undoRefusal classifies 404 and an un-undoable non-profile 409 too", () => {
  assert.equal(modelsMod.undoRefusal({ status: 404, data: { message: "no model change of yours to undo" } }).kind, "missing");
  assert.equal(modelsMod.undoRefusal({ status: 409, data: { message: "x", drifted: {}, change_set: { scope: "other" } } }).kind, "refused");
  assert.equal(modelsMod.undoRefusal({ status: 500, detail: "boom" }).kind, "error");
});

test("a Set in the SPA shows a toast whose Undo runs the same dry-run → confirm → undo flow", async () => {
  const { c, dispose } = await mountView();
  const row = c.querySelectorAll("tr").find((r) => /planner/.test(r.textContent) && r.querySelector("input"));
  row.querySelector("input").value = "qwen3:14b";
  byText(row, /^Set$/).click();
  await tick(6);
  const put = calls.find((x) => x.method === "PUT" && x.path === "/models/roles/model_planner");
  assert.ok(put);
  const t = document.body.querySelectorAll("div.toast").find((x) => /planner → ollama\/qwen3:14b/.test(x.textContent));
  assert.ok(t, "the success toast");
  const act = t.querySelector("button.toast-act");
  assert.ok(act, "the toast offers Undo");
  assert.equal(act.textContent, "Undo");
  assert.match(act.getAttribute("aria-label"), /^Undo: planner → ollama\/qwen3:14b/);
  undoAnswer = okUndo({ ...HISTORY[0], id: CS_NEW }, { model_planner: null });
  act.click();
  await tick();
  assert.deepEqual(undoCalls()[0].body, { change_set_id: CS_NEW, dry_run: true });
  byText(document.body.querySelector("div.modal-card"), /Undo it/).click();
  await tick(6);
  assert.deepEqual(undoCalls()[1].body, { change_set_id: CS_NEW });
  dispose();
});

test("the toast's Undo is time-limited", async () => {
  const { toast } = await import("../../app/ui/static/components.js");
  let ran = 0;
  toast("x → y", "ok", { duration: 20, action: { label: "Undo", onClick: () => { ran++; } } });
  const t = document.body.querySelectorAll("div.toast").at(-1);
  await new Promise((r) => setTimeout(r, 300));
  assert.equal(t.isConnected, false, "the toast (and its Undo) is gone after its window");
  const fresh = (() => { toast("a → b", "ok", { duration: 1000, action: { label: "Undo", onClick: () => { ran++; } } });
    return document.body.querySelectorAll("div.toast").at(-1); })();
  const b = fresh.querySelector("button.toast-act");
  b.click(); b.click();
  assert.equal(ran, 1, "one click runs it once");
});

test("a11y: the list and every Undo carry distinct names; the outcome panel is an alert", async () => {
  const { c, dispose } = await mountView();
  assert.equal(c.querySelector("ul.model-changes").getAttribute("aria-label"), "Recent model changes");
  const names = c.querySelectorAll("li.model-change").flatMap((r) => r.querySelectorAll("button"))
    .map((b) => b.getAttribute("aria-label"));
  assert.equal(names.length, 2);
  assert.notEqual(names[0], names[1]);
  assert.match(names[0], /^Undo role change 11111111 \(planner\)$/);
  assert.match(names[1], /^Undo reset all roles 22222222 \(coder, triage\)$/);
  assert.equal(c.querySelector("div.model-undo-msg").getAttribute("role"), "alert");
  dispose();
});

test("a user principal sees no history and never asks for it", async () => {
  globalThis.__whoami = { identity: "u1", role: "user", is_admin: false, key_id: 7, multi_user: true };
  await api.whoami();
  const { c, dispose } = await mountView();
  assert.ok(!calls.some((x) => x.path === "/models/changes"), "no GET /models/changes for a user");
  assert.doesNotMatch(c.textContent, /Recent model changes/);
  assert.equal(c.querySelectorAll("button").filter((b) => b.textContent === "Undo").length, 0);
  dispose();
});
