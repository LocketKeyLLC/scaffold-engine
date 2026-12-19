// §17.3141 — Settings › Access (admin only): Keys, People and Quotas over the §17.3140 admin API.
//
// The fetch stub answers with the server's real shapes (app/routers/access.py response models: ApiKeyOut /
// ApiKeyMinted, SsoSubjects, DelegateOut, QuotasOut, UsageOut). The views run on the fake DOM.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
globalThis.window.dispatchEvent = () => true;
globalThis.CustomEvent = globalThis.CustomEvent || class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } };
const copied = [];
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { clipboard: { writeText: async (t) => { copied.push(t); } } } });

const RAW = "sk-scaffold-made-up-raw-key-3141-aaaaaaaaaaaaaaaaaaaa";
const ISS = "https://idp.access-3141.test/realms/engine";
let KEYS = [
  { id: 3, label: "alice laptop", owner: "alice", role: "user", acts_for_users: false, created_at: "2026-12-10T10:00:00+00:00", revoked_at: null },
  { id: 4, label: "owui pipelines", owner: "owui", role: "user", acts_for_users: true, created_at: "2026-12-11T10:00:00+00:00", revoked_at: null },
];
const SSO = { enabled: true, issuer: ISS, subjects: [
  { issuer: ISS, subject: "a1b2", identity: null, acts_as: "sso:0f0f0f0f/a1b2", role: "user", mapped: false, display_name: "Dana",
    created_at: "2026-12-01T00:00:00+00:00", last_login_at: "2026-12-16T00:00:00+00:00", mapped_at: null, live_sessions: 2 },
] };
const DELEGATES = [
  { service: "owui", external_id: "7c1e", identity: "admin", acts_as: "admin", role: "admin", first_key_id: 4,
    created_at: "2026-12-02T00:00:00+00:00", mapped_at: "2026-12-03T00:00:00+00:00" },
];
const QUOTAS = { defaults: { concurrent_jobs: 2, jobs_per_day: 20, llm_usd_per_day: 5, llm_usd_per_month: 0, research_per_day: 10 },
  limits: { concurrent_jobs: { unit: "runs", period: "concurrent" }, jobs_per_day: { unit: "jobs", period: "day" },
    llm_usd_per_day: { unit: "USD", period: "day" }, llm_usd_per_month: { unit: "USD", period: "month" },
    research_per_day: { unit: "research runs", period: "day" } },
  admin_exempt: true,
  overrides: [{ identity: "alice", limits: { jobs_per_day: 3 }, updated_at: "2026-12-15T00:00:00+00:00", updated_by: "admin" }] };
const USAGE = { identity: "alice", role: "user", exempt: false, limits: {
  jobs_per_day: { used: 3, limit: 3, unlimited: false, unit: "jobs", period: "day", resets_at: "2026-12-18T00:00:00+00:00" } } };

// §17.3180 — GET /admin/frontdoor/owui (FrontdoorStatus); POST …/on and …/off flip it
const FD_OFF = { mode: "shared", on: false, since: null, key_id: null, key_readable: false, pipelines_token_configured: true,
  collected_at: null, recheck_seconds: 30, people: 0, admins: 0, service: "owui",
  summary: "Shared: everyone who signs in to Open WebUI uses the engine as you (the admin) and can see and change everything." };
const FD_ON = { ...FD_OFF, mode: "per_user", on: true, since: "2026-12-18T10:00:00+00:00", key_id: 12, key_readable: true,
  summary: "Per-person workspaces: each Open WebUI user sees only their own work. Waiting for Open WebUI to pick up its key (it checks every 30 seconds)." };
let FD = FD_OFF;
const OWUI_PEOPLE = [
  { service: "owui", external_id: "9f2a-made-up", identity: null, acts_as: "owui/9f2a-made-up", role: "user", first_key_id: 12,
    created_at: "2026-12-18T10:05:00+00:00", mapped_at: null, display_name: "Robin <robin@lab.test>", last_seen_at: "2026-12-18T10:06:00+00:00" },
];

let calls = [];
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
  if (u.pathname === "/admin/keys" && method === "GET") return json(200, KEYS);
  if (u.pathname === "/admin/keys" && method === "POST") {
    return json(201, { id: 9, label: body.label, owner: body.owner, role: body.role, acts_for_users: body.service,
                       created_at: "2026-12-17T00:00:00+00:00", revoked_at: null, raw_key: RAW });
  }
  if (/^\/admin\/keys\/\d+\/revoke$/.test(u.pathname)) return json(200, { revoked: 1 });
  if (u.pathname === "/admin/sso/subjects") return json(200, SSO);
  if (u.pathname === "/admin/delegates") return json(200, [...DELEGATES, ...OWUI_PEOPLE]);
  if (u.pathname === "/admin/delegates/this-is-me") return json(200, { ...OWUI_PEOPLE[0], identity: "admin", acts_as: "admin", role: "admin" });
  if (u.pathname === "/admin/frontdoor/owui" && method === "GET") return json(200, FD);
  if (u.pathname === "/admin/frontdoor/owui/on") { FD = FD_ON; return json(200, FD); }
  if (u.pathname === "/admin/frontdoor/owui/off") { FD = FD_OFF; return json(200, FD); }
  if (u.pathname === "/admin/frontdoor/owui/shared/rotate") { FD = { ...FD, shared_key_id: 31, shared_key_collected_at: null }; return json(200, FD); }
  if (u.pathname === "/admin/sso/subjects/map") return json(200, { ...SSO.subjects[0], role: body.role, mapped: true });
  if (u.pathname === "/admin/sso/subjects/revoke") return json(200, { revoked: 2 });
  if (u.pathname === "/admin/delegates/map") return json(200, DELEGATES[0]);
  if (u.pathname === "/admin/quotas") return json(200, QUOTAS);
  if (u.pathname === "/admin/quotas/set") return json(200, { identity: body.identity, limits: {} });
  if (u.pathname === "/admin/quotas/clear") return json(200, { cleared: true });
  if (u.pathname === "/admin/quotas/usage") return json(200, USAGE);
  return json(404, { detail: "not stubbed" });
};

const { PAGES, placeOf } = await import("../../app/ui/static/nav.js");
const { TABS, resolveTab, visibleTabs } = await import("../../app/ui/static/views/settings.js");
const acc = await import("../../app/ui/static/views/access.js");
const tick = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 0)); };
const byText = (root, re) => root.querySelectorAll("button").find((b) => re.test(b.textContent));
const dialog = () => document.body.querySelector("div.modal-card");
const posts = (path) => calls.filter((c) => c.method === "POST" && c.path === path);

async function mountView(sub) {
  for (const n of [...document.body.children]) if (!n.classList.contains("toast-host")) n.remove();
  calls = [];
  const c = document.createElement("div");
  document.body.append(c);
  const dispose = acc.default(c, { sub }, { embedded: true });
  await tick();
  return { c, dispose };
}

function setField(d, labelText, value) {
  const label = d.querySelectorAll("label").find((l) => l.textContent.startsWith(labelText));
  assert.ok(label, `a label "${labelText}"`);
  const ctl = document.getElementById(label.getAttribute("for"));
  assert.ok(ctl, `the label "${labelText}" points at its control`);
  if (ctl.getAttribute("type") === "checkbox") ctl.checked = !!value; else ctl.value = value;
  return ctl;
}

test("Access is an admin-only Settings tab with Keys / People / Quotas; a user never reaches it", () => {
  const byKey = Object.fromEntries(TABS.map(([k, l, admin]) => [k, { l, admin }]));
  assert.equal(byKey.access.admin, true);
  assert.ok(!visibleTabs(false).some(([k]) => k === "access"));
  assert.ok(visibleTabs(true).some(([k]) => k === "access"));
  assert.equal(resolveTab("access", true), "access");
  assert.equal(resolveTab("keys", true), "access");
  assert.equal(resolveTab("people", true), "access");
  assert.equal(resolveTab("access", false), visibleTabs(false)[0][0]);
  assert.equal(resolveTab("keys", false), visibleTabs(false)[0][0]);
  assert.deepEqual(acc.SUBTABS.map(([k]) => k), ["keys", "people", "quotas", "owui"]);
  assert.equal(acc.resolveSub("open-webui"), "owui");
  assert.equal(acc.resolveSub("sso"), "people");
  assert.equal(acc.resolveSub("delegates"), "people");
  assert.equal(acc.resolveSub("nope"), "keys");
  for (const id of ["settings-access-keys", "settings-access-people", "settings-access-quotas", "settings-access-owui"]) {
    const p = PAGES.find((x) => x.id === id);
    assert.ok(p && p.adminOnly, id);
  }
  assert.equal(placeOf("/access"), "settings");
});

test("pure helpers: the create body, people as one list, the mapping request, quota limits", () => {
  assert.deepEqual(acc.keyCreateBody({ label: "  bob phone ", owner: " ", role: "admin", service: false }),
    { label: "bob phone", owner: null, role: "admin", service: false });
  assert.deepEqual(acc.keyCreateBody({ label: "x", owner: "owui", role: "root", service: true }),
    { label: "x", owner: "owui", role: "user", service: true });
  const ppl = acc.peopleRows(SSO.subjects, DELEGATES);
  assert.deepEqual(ppl.map((p) => [p.kind, p.name, p.acts_as, acc.roleText(p), p.sessions]),
    [["sso", "Dana", "sso:0f0f0f0f/a1b2", "user (not mapped)", 2], ["delegate", "7c1e", "admin", "admin", null]]);
  assert.deepEqual(acc.mapRequest(ppl[0], { role: "admin", identity: " ops " }),
    ["/admin/sso/subjects/map", { subject: "a1b2", issuer: ISS, role: "admin", identity: "ops" }]);
  assert.deepEqual(acc.mapRequest(ppl[1], { role: "user", identity: "" }),
    ["/admin/delegates/map", { service: "owui", external_id: "7c1e", role: "user", identity: null }]);
  assert.deepEqual(acc.quotaLimits({ jobs_per_day: "", llm_usd_per_day: "2.5", concurrent_jobs: "0" }, { jobs_per_day: 3 }),
    { limits: { jobs_per_day: null, llm_usd_per_day: 2.5, concurrent_jobs: 0 } });
  assert.match(acc.quotaLimits({ jobs_per_day: "-1" }).error, /0 or more/);
  assert.match(acc.quotaLimits({ jobs_per_day: "lots" }).error, /0 or more/);
  assert.match(acc.quotaLimits({}, {}).error, /Nothing to set/);
  assert.equal(acc.limitText("llm_usd_per_day", 5), "$5.00");
  assert.equal(acc.limitText("jobs_per_day", 0), "no limit");
  assert.equal(acc.limitText("jobs_per_day", null), "default");
});

test("Keys: the table lists each key; a service key says so; Revoke asks first, then revokes that id", async () => {
  const { c, dispose } = await mountView("keys");
  assert.ok(calls.some((x) => x.method === "GET" && x.path === "/admin/keys"));
  const rows = c.querySelectorAll("tr").filter((r) => (r.getAttribute("data-key") || "").startsWith("key-"));
  assert.equal(rows.length, 2);
  assert.match(rows[0].textContent, /alice laptop/);
  assert.match(rows[1].textContent, /service/);
  const rv = rows[0].querySelectorAll("button").find((b) => b.textContent === "Revoke");
  assert.equal(rv.getAttribute("aria-label"), "Revoke key #3 (alice laptop)");
  rv.click();
  await tick();
  assert.equal(dialog().getAttribute("role"), "dialog");
  byText(dialog(), /Cancel/).click();
  await tick();
  assert.equal(posts("/admin/keys/3/revoke").length, 0, "Cancel revokes nothing");
  rv.click();
  await tick();
  byText(dialog(), /^Revoke$/).click();
  await tick();
  assert.equal(posts("/admin/keys/3/revoke").length, 1);
  dispose();
});

test("New key: an accessible form; the raw key is shown once with Copy and the warning, then gone", async () => {
  const { c, dispose } = await mountView("keys");
  byText(c, /^New key$/).click();
  await tick();
  const d = dialog();
  assert.equal(d.getAttribute("role"), "dialog");
  assert.equal(d.getAttribute("aria-modal"), "true");
  assert.equal(d.getAttribute("aria-label"), "New API key");
  for (const ctl of [...d.querySelectorAll("input"), ...d.querySelectorAll("select")]) {
    assert.ok(ctl.id && d.querySelectorAll("label").some((l) => l.getAttribute("for") === ctl.id), `control ${ctl.id} is labelled`);
  }
  const labelInput = document.getElementById(d.querySelectorAll("label")[0].getAttribute("for"));
  assert.equal(document.activeElement, labelInput, "focus starts on the first field");

  byText(d, /Create key/).click();      // blank label: refused in the dialog, nothing sent
  await tick();
  assert.equal(posts("/admin/keys").length, 0);
  assert.match(d.querySelector("p.form-error").textContent, /Label is required/);

  setField(d, "Label", "bob phone");
  setField(d, "Owner", "bob");
  setField(d, "Role", "admin");
  byText(d, /Create key/).click();
  await tick();
  assert.deepEqual(posts("/admin/keys")[0].body, { label: "bob phone", owner: "bob", role: "admin", service: false });

  const s = dialog();
  assert.match(s.getAttribute("aria-label"), /Key #9 created/);
  const box = s.querySelectorAll("input").find((i) => i.getAttribute("aria-label") === "New key");
  assert.equal(box.value, RAW);
  assert.ok(box.hasAttribute("readonly"));
  assert.match(s.textContent, /won't see it again/);
  const copyBtn = byText(s, /^Copy$/);
  assert.equal(document.activeElement, copyBtn, "focus lands on Copy");
  copyBtn.click();
  await tick();
  assert.deepEqual(copied, [RAW]);
  assert.equal(copyBtn.textContent, "Copied");
  byText(s, /I've stored it/).click();
  await tick();
  assert.equal(box.value, "", "the box is emptied on close");
  assert.equal(dialog(), null);
  assert.ok(!document.body.textContent.includes(RAW), "the raw key is nowhere on the page afterwards");
  assert.ok(calls.filter((x) => x.method === "GET" && x.path === "/admin/keys").length >= 2, "the list reloads");
  dispose();
});

test("People: SSO subjects and front-door users in one table; Edit maps the role; sign out everywhere", async () => {
  const { c, dispose } = await mountView("people");
  assert.ok(calls.some((x) => x.path === "/admin/sso/subjects") && calls.some((x) => x.path === "/admin/delegates"));
  const rows = c.querySelectorAll("tr").filter((r) => r.getAttribute("data-key"));
  assert.equal(rows.length, 3);
  assert.match(rows[0].textContent, /Dana/);
  assert.match(rows[0].textContent, /user \(not mapped\)/);
  assert.match(rows[1].textContent, /Open WebUI/);
  // §17.3182 — a front-door user is shown by the name Open WebUI sent, with the id under it
  assert.match(rows[2].textContent, /Robin <robin@lab\.test>/);
  assert.match(rows[2].textContent, /9f2a-made-up/);
  byText(rows[0], /^Edit$/).click();
  await tick();
  const d = dialog();
  setField(d, "Role", "admin");
  setField(d, "Acts as", "ops");
  byText(d, /^Save$/).click();
  await tick();
  assert.deepEqual(posts("/admin/sso/subjects/map")[0].body, { subject: "a1b2", issuer: ISS, role: "admin", identity: "ops" });
  const again = c.querySelectorAll("tr").filter((r) => r.getAttribute("data-key"));
  byText(again[0], /Sign out everywhere/).click();
  await tick();
  byText(dialog(), /^Sign out$/).click();
  await tick();
  assert.deepEqual(posts("/admin/sso/subjects/revoke")[0].body, { subject: "a1b2", issuer: ISS });
  const fresh = c.querySelectorAll("tr").filter((r) => r.getAttribute("data-key"));
  byText(fresh[1], /^Edit$/).click();
  await tick();
  byText(dialog(), /^Save$/).click();
  await tick();
  assert.deepEqual(posts("/admin/delegates/map")[0].body, { service: "owui", external_id: "7c1e", role: "admin", identity: "admin" });
  dispose();
});

test("Quotas: defaults read-only, an override edited (blank drops it), usage per principal, clear asks first", async () => {
  const { c, dispose } = await mountView("quotas");
  assert.match(c.textContent, /New jobs today/);
  assert.match(c.textContent, /\$5\.00/);
  const row = c.querySelectorAll("tr").find((r) => r.getAttribute("data-key") === "quota-alice");
  assert.ok(row);
  assert.match(row.textContent, /default \(2\)/);
  byText(row, /^Edit$/).click();
  await tick();
  const d = dialog();
  setField(d, "New jobs today", "");
  setField(d, "Research runs today", "4");
  byText(d, /^Save$/).click();
  await tick();
  assert.deepEqual(posts("/admin/quotas/set")[0].body, { identity: "alice", limits: { jobs_per_day: null, research_per_day: 4 } });

  const row2 = c.querySelectorAll("tr").find((r) => r.getAttribute("data-key") === "quota-alice");
  byText(row2, /^Usage$/).click();
  await tick();
  const q = calls.find((x) => x.path === "/admin/quotas/usage");
  assert.equal(q.query.get("identity"), "alice");
  assert.match(c.textContent, /3 \/ 3/);

  byText(row2, /^Clear$/).click();
  await tick();
  byText(dialog(), /^Clear$/).click();
  await tick();
  assert.deepEqual(posts("/admin/quotas/clear")[0].body, { identity: "alice" });
  dispose();
});

test("a view change cancels an open Access dialog (askForm joins the open-dialog registry)", async () => {
  const { cancelOpenDialogs } = await import("../../app/ui/static/components.js");
  const { c, dispose } = await mountView("keys");
  byText(c, /^New key$/).click();
  await tick();
  assert.ok(dialog());
  cancelOpenDialogs();
  await tick();
  assert.equal(dialog(), null);
  assert.equal(posts("/admin/keys").length, 0);
  dispose();
});

// ── §17.3180–3186 — Open WebUI per-person workspaces, This is me, and the quota defaults for everyone ──────────────

test("owuiView: shared, waiting, broken and working read as different headlines with the right actions", () => {
  const shared = acc.owuiView(FD_OFF);
  assert.equal(shared.headline, "One shared workspace");
  assert.deepEqual(shared.actions.map(([a]) => a), ["on"]);
  assert.match(shared.actions[0][1], /their own private workspace/);
  const waiting = acc.owuiView(FD_ON);
  const working = acc.owuiView({ ...FD_ON, collected_at: "2026-12-18T10:01:00+00:00" });
  const noToken = acc.owuiView({ ...FD_ON, pipelines_token_configured: false });
  const unreadable = acc.owuiView({ ...FD_ON, key_readable: false, collected_at: "2026-12-18T10:01:00+00:00" });
  assert.deepEqual([waiting.tone, working.tone, noToken.tone, unreadable.tone], ["warn", "ok", "err", "err"]);
  assert.match(waiting.headline, /waiting/);
  assert.match(noToken.headline, /cannot connect/);
  for (const v of [waiting, working, noToken, unreadable]) assert.deepEqual(v.actions.map(([a]) => a), ["rotate", "off"]);
  // This is me: only a delegate row already acting as the signed-in admin counts as done
  const [robin] = acc.peopleRows([], OWUI_PEOPLE);
  assert.equal(acc.isMe(robin, "admin"), false);
  assert.equal(acc.isMe({ ...robin, role: "admin", acts_as: "admin" }, "admin"), true);
  assert.equal(acc.isMe({ ...robin, role: "admin", acts_as: "admin" }, null), false);
  assert.equal(acc.isMe({ ...robin, kind: "sso", role: "admin", acts_as: "admin" }, "admin"), false);
});

test("Open WebUI tab: one switch turns private workspaces on, explains what people see; This is me maps my account", async () => {
  const api = await import("../../app/ui/static/api.js");
  const prevFetch = globalThis.fetch;
  globalThis.fetch = (url, init = {}) => (new URL(String(url), "http://h").pathname === "/auth/whoami"
    ? json(200, { identity: "admin", role: "admin", is_admin: true }) : prevFetch(url, init));
  await api.whoami();
  FD = FD_OFF;
  try {
    const { c, dispose } = await mountView("owui");
    assert.match(c.textContent, /One shared workspace/);
    assert.match(c.textContent, /see and change every job/);
    assert.match(c.textContent, /What each person sees/);
    for (const line of acc.OWUI_EXPLAIN) assert.ok(c.textContent.includes(line), line);
    // only Open WebUI's own users are listed here, by the name Open WebUI sent
    const rows = c.querySelectorAll("tr").filter((r) => r.getAttribute("data-key"));
    assert.deepEqual(rows.map((r) => r.getAttribute("data-key")), ["fd:owui|7c1e", "fd:owui|9f2a-made-up"]);
    assert.match(rows[1].textContent, /Robin <robin@lab\.test>/);
    // the account already mapped to me says so and offers no This is me; the other one does
    assert.match(rows[0].textContent, /admin \(you\)/);
    assert.ok(!byText(rows[0], /^This is me$/) && byText(rows[1], /^This is me$/));

    byText(c, /their own private workspace/).click();
    await tick();
    assert.match(dialog().textContent, /nothing to paste/);
    byText(dialog(), /^Turn on$/).click();
    await tick();
    assert.equal(posts("/admin/frontdoor/owui/on").length, 1);
    assert.match(c.textContent, /waiting for Open WebUI to pick up its key/);
    assert.ok(byText(c, /Go back to one shared workspace/) && byText(c, /Replace the connection key/));

    const robin = c.querySelectorAll("tr").find((r) => r.getAttribute("data-key") === "fd:owui|9f2a-made-up");
    byText(robin, /^This is me$/).click();
    await tick();
    assert.match(dialog().textContent, /Only do this for your own account/);
    byText(dialog(), /^This is me$/).click();
    await tick();
    assert.deepEqual(posts("/admin/delegates/this-is-me")[0].body, { service: "owui", external_id: "9f2a-made-up" });

    byText(c, /Go back to one shared workspace/).click();
    await tick();
    byText(dialog(), /^Go back$/).click();
    await tick();
    assert.equal(posts("/admin/frontdoor/owui/off").length, 1);
    assert.match(c.textContent, /One shared workspace/);
    dispose();
  } finally {
    globalThis.fetch = prevFetch;
    FD = FD_OFF;
  }
});

test("§17.3230 owuiView: shared mode says Open WebUI has its own key (never the master key) and offers to replace it", () => {
  const none = acc.owuiView({ ...FD_OFF, shared_key_id: null });
  assert.deepEqual(none.actions.map(([a]) => a), ["on"], "nothing to replace before Open WebUI collected a key");
  assert.match(none.key, /with its next message/);
  assert.match(none.key, /never holds your master key/);
  const held = acc.owuiView({ ...FD_OFF, shared_key_id: 30, shared_key_readable: true, shared_key_collected_at: "2026-12-19T10:00:00+00:00" });
  assert.deepEqual(held.actions.map(([a]) => a), ["on", "shared-rotate"]);
  assert.match(held.key, /its own key, never your master key\. Last picked up/);
  const notYet = acc.owuiView({ ...FD_OFF, shared_key_id: 30, shared_key_readable: true });
  assert.match(notYet.key, /Not picked up since the engine last started/);
  assert.match(acc.owuiView({ ...FD_OFF, pipelines_token_configured: false }).key, /make deploy/);
  assert.match(acc.owuiView({ ...FD_OFF, shared_key_id: 30, shared_key_readable: false }).key, /replace Open WebUI's key by itself/);
  assert.equal(acc.owuiView(FD_ON).key, undefined, "per-person workspaces: the shared line is not shown");
  assert.equal(acc.owuiSharedKeyText(FD_ON), "");
});

test("§17.3230 Open WebUI tab: Replace Open WebUI's key asks first, then rotates the shared key", async () => {
  FD = { ...FD_OFF, shared_key_id: 30, shared_key_readable: true, shared_key_collected_at: "2026-12-19T10:00:00+00:00" };
  try {
    const { c, dispose } = await mountView("owui");
    assert.match(c.querySelector("[data-owui-shared-key]").textContent, /never your master key/);
    byText(c, /^Replace Open WebUI's key$/).click();
    await tick();
    assert.match(dialog().textContent, /old one stops working at once/);
    assert.match(dialog().textContent, /nothing to paste/);
    byText(dialog(), /^Replace the key$/).click();
    await tick();
    assert.equal(posts("/admin/frontdoor/owui/shared/rotate").length, 1);
    assert.match(c.querySelector("[data-owui-shared-key]").textContent, /Not picked up since the engine last started/);
    dispose();
  } finally {
    FD = FD_OFF;
  }
});

test("Quotas: the defaults for everyone are explained, changeable here (identity *), and say what a person sees", async () => {
  const { c, dispose } = await mountView("quotas");
  assert.match(c.textContent, /Defaults for everyone who is not an admin/);
  assert.match(c.textContent, /built-in defaults/);
  assert.ok(c.textContent.includes(acc.QUOTA_HIT_TEXT));
  assert.match(acc.QUOTA_HIT_TEXT, /Work already running is never stopped/);
  byText(c, /^Change defaults$/).click();
  await tick();
  const d = dialog();
  setField(d, "New jobs today", "4");
  byText(d, /^Save$/).click();
  await tick();
  assert.deepEqual(posts("/admin/quotas/set")[0].body, { identity: "*", limits: { jobs_per_day: 4 } });
  assert.match(acc.defaultsText({ everyone: { jobs_per_day: 4 }, admin_exempt: true }), /You changed some of these/);
  assert.match(acc.defaultsText({ everyone: {}, admin_exempt: false }), /Admins are limited too/);
  dispose();
});
