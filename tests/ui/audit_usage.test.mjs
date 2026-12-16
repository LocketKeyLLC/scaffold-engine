// §17.3032 / §17.3034 — the Audit tab (admin only) and the Usage tab (everyone): their place in Settings and the
// pure helpers that build the GET /audit query and render a principal's quota usage.
import { test } from "node:test";
import assert from "node:assert/strict";
import { PAGES, placeOf } from "../../app/ui/static/nav.js";
import { TABS, resolveTab, visibleTabs } from "../../app/ui/static/views/settings.js";
import { auditQuery, credentialOf, targetOf } from "../../app/ui/static/views/audit.js";
import { pressure, usageText } from "../../app/ui/static/views/usage.js";

test("Audit is an admin-only Settings tab; Usage is everyone's", () => {
  const byKey = Object.fromEntries(TABS.map(([k, l, admin]) => [k, { l, admin }]));
  assert.equal(byKey.audit.admin, true);
  assert.equal(byKey.usage.admin, false);
  assert.ok(!visibleTabs(false).some(([k]) => k === "audit"), "a user never sees the Audit tab");
  assert.ok(visibleTabs(false).some(([k]) => k === "usage"));
  assert.ok(visibleTabs(true).some(([k]) => k === "audit"));
  assert.equal(resolveTab("audit", false), visibleTabs(false)[0][0], "a user asking for #/settings/audit lands elsewhere");
  assert.equal(resolveTab("audit", true), "audit");
  const pages = Object.fromEntries(PAGES.map((p) => [p.id, p]));
  assert.equal(pages["settings-audit"].adminOnly, true);
  assert.ok(!pages["settings-usage"].adminOnly);
  assert.equal(placeOf("/audit"), "settings");
  assert.equal(placeOf("/usage"), "settings");
});

test("auditQuery sends only the filters set, the cursor when paging, and the page size", () => {
  assert.deepEqual(auditQuery({}), { limit: 50 });
  assert.deepEqual(auditQuery({ actor: " alice ", action: "", target: "  ", outcome: "denied" }, "c1", 20),
    { limit: 20, actor: "alice", outcome: "denied", cursor: "c1" });
  assert.deepEqual(auditQuery({ action: "http:POST /jobs", target: "42" }, null),
    { limit: 50, action: "http:POST /jobs", target: "42" });
});

test("an event's credential and target read as words", () => {
  assert.equal(credentialOf({ actor: "sso:x", session_ref: "0123456789abcdef" }), "SSO session 01234567");
  assert.equal(credentialOf({ actor: "owui/7", via_service: "owui", key_id: 3 }), "via owui");
  assert.equal(credentialOf({ actor: "alice", key_id: 3 }), "key #3");
  assert.equal(credentialOf({ actor: "admin", key_id: null }), "master key");
  assert.equal(credentialOf({ actor: null }), "—");
  assert.equal(targetOf({ target_type: "job", target_id: "1234abcd-0000-4000-8000-000000000000" }), "job 1234abcd");
  assert.equal(targetOf({ target_type: "secret", target_id: "DB_PASS" }), "secret DB_PASS");
  assert.equal(targetOf({ target_id: null }), "");
});

test("usage reads as used / limit, money as dollars, and flags pressure", () => {
  assert.equal(usageText("jobs_per_day", { used: 3, limit: 10, unlimited: false }), "3 / 10");
  assert.equal(usageText("llm_usd_per_day", { used: 1.2, limit: 5, unlimited: false }), "$1.20 / $5.00");
  assert.equal(usageText("concurrent_jobs", { used: 2, limit: 0, unlimited: true }), "2 (no limit)");
  assert.equal(pressure({ used: 10, limit: 10, unlimited: false }), "over");
  assert.equal(pressure({ used: 8, limit: 10, unlimited: false }), "near");
  assert.equal(pressure({ used: 1, limit: 10, unlimited: false }), "");
  assert.equal(pressure({ used: 99, limit: 0, unlimited: true }), "");
});
