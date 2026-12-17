// §17.3130 / §17.3133 — the console says which engine it talks to (Settings › About + the rail menu) and shows the
// published eval scorecard (Settings › Scorecard, GET /scorecard). Both are everyone's tabs, not admin-only.
//
// The scorecard fixture IS the committed docs/scorecard.json (the real producer's output, scripts/scorecard.py), so
// the view is driven with the shape GET /scorecard serves; the whoami bodies carry the real §17.3060 engine shape.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
globalThis.window.dispatchEvent = () => true;
globalThis.CustomEvent = globalThis.CustomEvent || class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } };

const CARD = JSON.parse(readFileSync(new URL("../../docs/scorecard.json", import.meta.url), "utf8"));
const SHA = "0123456789abcdef0123456789abcdef01234567";
const { UI_BUILD } = await import("../../app/ui/static/prefs.js");
let WHO = { identity: "alice", role: "user", is_admin: false, key_id: 7, multi_user: true,
  engine: { version: "v1.8.0", commit: SHA, dirty: false }, ui_build: UI_BUILD };
let scorecardAnswer = () => [200, CARD];

const json = (status, body) => Promise.resolve({
  ok: status < 400, status, statusText: String(status),
  headers: { get: (h) => (String(h).toLowerCase() === "content-type" ? "application/json" : null) },
  json: async () => body, text: async () => JSON.stringify(body),
});
let calls = [];
globalThis.fetch = (url, init = {}) => {
  const u = new URL(String(url), "http://h");
  calls.push(u.pathname);
  if (u.pathname === "/auth/whoami") return json(200, WHO);
  if (u.pathname === "/scorecard") { const [s, b] = scorecardAnswer(); return json(s, b); }
  return json(200, {});
};

const eb = await import("../../app/ui/static/engine_build.js");
const { PAGES, placeOf } = await import("../../app/ui/static/nav.js");
const { TABS, resolveTab, visibleTabs } = await import("../../app/ui/static/views/settings.js");
const sc = await import("../../app/ui/static/views/scorecard.js");
const aboutMod = await import("../../app/ui/static/views/about.js");
const tick = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise((r) => setTimeout(r, 0)); };

async function mountView(fn) {
  for (const n of [...document.body.children]) if (!n.classList.contains("toast-host")) n.remove();
  calls = [];
  const c = document.createElement("div");
  document.body.append(c);
  const dispose = fn(c, {}, { embedded: true });
  await tick();
  return { c, dispose };
}

test("Scorecard and About are Settings tabs every principal sees, reachable by path, alias and the palette", () => {
  const byKey = Object.fromEntries(TABS.map(([k, l, admin]) => [k, { l, admin }]));
  assert.equal(byKey.scorecard.admin, false);
  assert.equal(byKey.about.admin, false);
  for (const admin of [false, true]) {
    const keys = visibleTabs(admin).map(([k]) => k);
    assert.ok(keys.includes("scorecard") && keys.includes("about"), `admin=${admin}`);
  }
  assert.equal(resolveTab("scorecard", false), "scorecard");
  assert.equal(resolveTab("evals", false), "scorecard");
  assert.equal(resolveTab("version", false), "about");
  const pages = Object.fromEntries(PAGES.map((p) => [p.id, p]));
  assert.equal(pages["settings-scorecard"].path, "/settings/scorecard");
  assert.ok(!pages["settings-scorecard"].adminOnly && !pages["settings-about"].adminOnly);
  assert.equal(placeOf("/scorecard"), "settings");
  assert.equal(placeOf("/about"), "settings");
});

test("engine identity reads as words: short SHA, local changes, unknown builds, console skew", () => {
  assert.equal(eb.shortSha(SHA), "01234567");
  assert.equal(eb.shortSha(`${SHA}-dirty`), "01234567");
  assert.equal(eb.shortSha("unknown"), "unknown");
  assert.equal(eb.shortSha(""), "unknown");
  assert.equal(eb.engineLine({ version: "v1.8.0", commit: SHA, dirty: false }), "v1.8.0 · 01234567");
  assert.equal(eb.engineLine({ version: "v1.8.0-3-g0123456-dirty", commit: `${SHA}-dirty`, dirty: true }),
    "v1.8.0-3-g0123456-dirty · 01234567 + local changes");
  assert.equal(eb.engineLine({ version: "unknown", commit: "unknown", dirty: false }), "version unknown · commit unknown");
  assert.equal(eb.engineLine(undefined), null);
  assert.equal(eb.consoleSkew("r51", "r51"), null);
  assert.equal(eb.consoleSkew("r51", undefined), null, "an older engine reports no ui_build: nothing to compare");
  assert.equal(eb.consoleSkew("r51", "unknown"), null);
  assert.match(eb.consoleSkew("r50", "r51"), /This tab runs console r50, but the engine now serves r51\. Reload/);
});

test("a measured run's commit is compared with the running engine's, plainly", () => {
  assert.equal(eb.commitRelation(SHA, SHA).same, true);
  assert.match(eb.commitRelation(SHA, `${SHA}-dirty`).text, /the commit this engine runs/);
  const other = "fedcba9876543210fedcba9876543210fedcba98";
  const r = eb.commitRelation(SHA, other);
  assert.equal(r.same, false);
  assert.match(r.text, /Measured on commit 01234567; this engine runs fedcba98\. The numbers describe a different build/);
  assert.equal(eb.commitRelation(SHA, "unknown").same, null);
  assert.match(eb.commitRelation(SHA, "unknown").text, /without a commit stamp/);
  assert.match(eb.commitRelation(null, SHA).text, /did not record/);
});

test("metric cells: value, interval or its note, previous with the signed change", () => {
  const m = { value: 0.973, n: 262, ci: { low: 0.946, high: 0.987, method: "wilson", level: 0.95 }, ci_note: null,
    previous: { value: 0.992, measured_at: "2026-12-15T09:40:58Z", run: "20261215T093441Z" } };
  assert.equal(sc.intervalText(m), "0.946 – 0.987");
  assert.equal(sc.changeOf(m), "-0.019");
  assert.equal(sc.previousText(m), "0.992 (-0.019) 2026-12-15");
  assert.equal(sc.changeOf({ ...m, value: 1.0, previous: { ...m.previous, value: 0.9 } }), "+0.100");
  assert.equal(sc.changeOf({ ...m, previous: { ...m.previous, value: 0.973 } }), "0.000");
  assert.equal(sc.previousText({ ...m, previous: null }), "first run");
  assert.equal(sc.intervalText({ ...m, ci: null, ci_note: "n < 10: no interval" }), "n < 10: no interval");
  assert.equal(sc.intervalText({ ...m, ci: null }), "—");
});

test("the Scorecard tab renders every measured metric and every not-measured suite from GET /scorecard", async () => {
  scorecardAnswer = () => [200, CARD];
  WHO = { ...WHO, engine: { version: "v1.8.0", commit: CARD.run.engine_commit, dirty: false } };
  const { c, dispose } = await mountView(sc.default);
  assert.ok(calls.includes("/scorecard"));
  const { measured, notMeasured } = sc.partition(CARD);
  assert.ok(measured.length > 1 && notMeasured.length > 1, "the committed card has several of each");
  const rows = c.querySelectorAll("tr.sc-row");
  const metricCount = measured.reduce((n, s) => n + s.metrics.length, 0);
  assert.equal(rows.length, metricCount + notMeasured.length, "one row per metric plus one per skipped suite");
  const txt = c.textContent;
  for (const s of measured) {
    assert.ok(txt.includes(s.title), s.title);
    assert.ok(txt.includes(s.reproduce), `${s.id}: its reproduction command is shown`);
    for (const m of s.metrics) {
      if (m.status === "measured") {
        assert.ok(txt.includes(sc.intervalText(m)) && txt.includes(sc.previousText(m)), `${s.id}/${m.id}`);
      } else {
        assert.ok(txt.includes(m.reason), `${s.id}/${m.id}: the not-measured reason`);
      }
    }
  }
  for (const s of notMeasured) assert.ok(txt.includes(s.title) && txt.includes(s.reason), s.id);
  // the last MEASURED metric of the last measured suite (not just the first) carries its n. §17.3134 — a measured
  // suite's last metric can itself be not-measured (v2's citation faithfulness: n null, a reason instead), so pick it
  // by status, not position.
  const last = measured.at(-1).metrics.filter((m) => m.status === "measured").at(-1);
  assert.ok(last && Number.isInteger(last.n), "the last measured suite has a measured metric with an n");
  assert.ok(txt.includes(String(last.n)));
  assert.match(txt, /the commit this engine runs/);
  assert.ok(txt.includes(CARD.run.nightly_run));
  assert.match(txt, /docs\/SCORECARD\.md/);
  dispose();
});

test("a scorecard measured on another build says so; a build without one shows the server's how-to", async () => {
  WHO = { ...WHO, engine: { version: "v1.9.0", commit: SHA, dirty: false } };
  scorecardAnswer = () => [200, CARD];
  let { c, dispose } = await mountView(sc.default);
  assert.match(c.textContent, /this engine runs 01234567\. The numbers describe a different build/);
  assert.equal(c.querySelectorAll("dd.sc-warn").length, 1);
  dispose();
  const how = "No scorecard in this engine: docs/scorecard.json was not in the build. Write it with `make scorecard`.";
  scorecardAnswer = () => [404, { detail: how }];
  ({ c, dispose } = await mountView(sc.default));
  assert.match(c.textContent, /No scorecard in this build/);
  assert.ok(c.textContent.includes(how));
  assert.equal(c.querySelectorAll("tr.sc-row").length, 0);
  dispose();
});

test("About reads whoami fresh: version, deployed short SHA with a copy button, and a console skew to reload", async () => {
  WHO = { ...WHO, engine: { version: "v1.8.0", commit: SHA, dirty: false }, ui_build: UI_BUILD };
  let { c, dispose } = await mountView(aboutMod.default);
  assert.ok(calls.includes("/auth/whoami"), "About asks the engine, not the boot-time cache");
  let txt = c.textContent;
  assert.match(txt, /v1\.8\.0/);
  assert.ok(txt.includes("01234567") && !txt.includes(SHA.slice(0, 12)), "the short SHA is shown");
  const copyBtn = c.querySelectorAll("button").find((b) => /Copy/.test(b.textContent));
  assert.ok(copyBtn, "a copy button for the full commit");
  let copied = null;
  Object.defineProperty(globalThis, "navigator", { value: { clipboard: { writeText: async (t) => { copied = t; } } }, configurable: true });
  copyBtn.click();
  await tick();
  assert.equal(copied, SHA, "copies the full commit");
  assert.equal(c.querySelectorAll(".about-skew").length, 0, "same console build: no skew notice");
  dispose();

  WHO = { ...WHO, engine: { version: "unknown", commit: "unknown", dirty: false }, ui_build: "r999" };
  ({ c, dispose } = await mountView(aboutMod.default));
  txt = c.textContent;
  assert.match(txt, /built without a commit stamp/);
  assert.equal(c.querySelectorAll("button").filter((b) => /Copy/.test(b.textContent)).length, 0, "nothing to copy");
  assert.match(txt, new RegExp(`This tab runs console ${UI_BUILD}, but the engine now serves r999`));
  assert.ok(c.querySelector(".about-skew").querySelectorAll("button").some((b) => b.textContent === "Reload"));
  dispose();
});
