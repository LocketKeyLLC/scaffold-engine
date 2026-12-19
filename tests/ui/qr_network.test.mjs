// §17.3168 — Settings › Network (admin) in plain language, with QR codes drawn in the console itself.
//
// The QR encoder is checked module-for-module against python-qrcode 7.4.2 (tests/ui/fixtures/qr_vectors.json, made by an
// independent encoder: byte mode, fixed masks, versions 2–15, all four error-correction levels). The page is driven
// with the shape GET /network serves (app/modules/lan_presence.status) on the fake DOM.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
globalThis.window.dispatchEvent = () => true;
globalThis.CustomEvent = globalThis.CustomEvent || class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } };
const copied = [];
Object.defineProperty(globalThis, "navigator", { configurable: true, value: { clipboard: { writeText: async (t) => { copied.push(t); } } } });

const VECTORS = JSON.parse(readFileSync(new URL("./fixtures/qr_vectors.json", import.meta.url), "utf8"));
const qr = await import("../../app/ui/static/qr.js");
const net = await import("../../app/ui/static/views/network.js");
const { TABS, resolveTab, visibleTabs } = await import("../../app/ui/static/views/settings.js");
const { PAGES } = await import("../../app/ui/static/nav.js");
const about = await import("../../app/ui/static/views/about.js");

const NOW = new Date().toISOString();
function status(over = {}) {
  return {
    shared: true, name: "scaffold.local", name_url: "http://scaffold.local:8000", address: "10.44.0.42",
    address_url: "http://10.44.0.42:8000", network: "10.44.0.0/24", interface: "eth9", changed_at: NOW,
    previous_address: "10.44.0.45",
    name_service: { present: true, fresh: true, updated_at: NOW, connected: true,
                    publisher: { available: true, running: true, error: null } },
    protection: { present: true, version: 2, applied_at: NOW, ok: true, error: null, enabled: true,
                  allowed: ["10.44.0.25"], source: "access.json" },
    access: { version: 1, enabled: true, home_network: null, updated_at: NOW, updated_by: "admin", source: "access.json",
              error: null, devices: [{ address: "10.44.0.25", label: "panel", added_at: NOW, added_by: "admin" }] },
    can_change: true,
    this_device: { address: "10.44.0.31", is_engine_host: false, allowed: false },
    notifications_url: "http://scaffold.local:8095/made-up-topic-3168",
    problems: [],
    ...over,
  };
}

// ── the encoder ────────────────────────────────────────────────────────────

test("the QR encoder matches an independent encoder module for module", () => {
  assert.ok(VECTORS.cases.length >= 6);
  for (const c of VECTORS.cases) {
    const got = qr.encode(c.text, { ecl: c.ecl, mask: c.mask });
    assert.equal(got.version, c.version, c.text);
    const rows = got.modules.map((r) => r.map((m) => (m ? "1" : "0")).join(""));
    assert.deepEqual(rows, c.rows, `${c.ecl} v${c.version} mask ${c.mask}: ${c.text.slice(0, 40)}`);
  }
});

test("the encoder picks a mask itself and still matches that mask's reference", () => {
  const c = VECTORS.cases[0];
  const auto = qr.encode(c.text, { ecl: c.ecl });
  assert.ok(auto.mask >= 0 && auto.mask <= 7);
  assert.deepEqual(auto.modules, qr.encode(c.text, { ecl: c.ecl, mask: auto.mask }).modules);
});

test("a QR image is black on white with a quiet zone and an accessible name", () => {
  const svg = qr.qrSvg("http://scaffold.local:8000/ui/", { label: 'QR "code" <x>' });
  const v = qr.encode("http://scaffold.local:8000/ui/").size + 8;
  assert.match(svg, new RegExp(`viewBox="0 0 ${v} ${v}"`));
  assert.ok(svg.includes('fill="#fff"') && svg.includes('fill="#000"') && svg.includes('role="img"'));
  assert.ok(svg.includes("aria-label=\"QR &quot;code&quot; &lt;x&gt;\""));
  assert.throws(() => qr.encode("x".repeat(3000)), /too long/);
});

// ── the tab ────────────────────────────────────────────────────────────────

test("Network is an admin tab with plain aliases and a palette entry", () => {
  const row = TABS.find(([k]) => k === "network");
  assert.ok(row && row[2] === true);
  assert.ok(!visibleTabs(false).some(([k]) => k === "network"));
  for (const alias of ["lan", "phone", "devices", "wifi"]) assert.equal(resolveTab(alias, true), "network");
  assert.ok(PAGES.some((p) => p.path === "/settings/network" && p.adminOnly));
});

// ── the page ───────────────────────────────────────────────────────────────

const noop = () => {};
const handlers = (over = {}) => ({ onChange: noop, onAction: noop, onAddThis: noop, onAddAddress: noop, onRemove: noop, ...over });

test("a working setup leads with the name, the address today, a QR to open it, and the status in words", () => {
  const page = net.networkView(status(), handlers());
  const text = page.textContent;
  assert.ok(text.includes("Reachable on your network"));
  assert.ok(text.includes("http://scaffold.local:8000") && text.includes("10.44.0.42 today"));
  assert.ok(text.includes("running — scaffold.local points at this computer"));
  assert.ok(text.includes("Protection") && text.includes("active (applied"));
  assert.ok(text.includes("10.44.0.45 → 10.44.0.42. scaffold.local followed it; nothing to do."));
  const codes = page.querySelectorAll("div.qr-code");
  assert.equal(codes.length, 2);                                     // the console + notifications
  assert.ok(codes[0].innerHTML.includes('aria-label="QR code for http://scaffold.local:8000/ui/"'));
  assert.ok(codes[1].innerHTML.includes("http://scaffold.local:8095/made-up-topic-3168"));
});

test("when the name does not work the page leads with the address, and the QR opens the address", () => {
  const st = status({ name_service: { present: true, fresh: true, updated_at: NOW, connected: true,
                                      publisher: { available: false, running: false, error: "avahi-publish is not installed" } } });
  assert.equal(net.nameWorks(st), false);
  assert.equal(net.phoneUrl(st), "http://10.44.0.42:8000/ui/");
  const page = net.networkView(st, handlers());
  assert.ok(page.textContent.includes("for now — scaffold.local is not working at the moment"));
  assert.ok(page.querySelector("div.qr-code").innerHTML.includes("http://10.44.0.42:8000/ui/"));
});

test("each problem says what it means and offers the command or the button", () => {
  const actions = [];
  const st = status({ problems: [
    { code: "protection_old", severity: "error", title: "Protection is the older kind", means: "tied to an old address",
      fix: { kind: "command", command: "bash scripts/lan_setup.sh on", note: "Run it once; it asks for your password one time." } },
    { code: "name_not_published", severity: "warning", title: "scaffold.local is not announced",
      means: "Another device on your network already answers to scaffold.local.",
      fix: { kind: "button", action: "republish", label: "Announce the name again" } },
  ] });
  const page = net.networkView(st, handlers({ onAction: (a) => actions.push(a) }));
  const cards = page.querySelectorAll("div.net-problem");
  assert.equal(cards.length, 2);
  assert.equal(cards[0].getAttribute("role"), "alert");
  assert.ok(cards[0].textContent.includes("bash scripts/lan_setup.sh on") && cards[0].textContent.includes("password one time"));
  const btn = cards[1].querySelectorAll("button").find((b) => b.textContent === "Announce the name again");
  btn.click();
  assert.deepEqual(actions, ["republish"]);
});

test("not shared: the page says what that means and the one command, nothing else", () => {
  const st = { shared: false, problems: [{ code: "not_shared", severity: "info", title: "Not shared on your network",
    means: "Only this computer can use the engine.", fix: { kind: "command", command: "bash scripts/lan_setup.sh on", note: "once" } }] };
  const page = net.networkView(st, handlers());
  assert.ok(page.textContent.includes("Only this computer can use the engine.") && !page.querySelector("div.qr-code"));
});

test("the switch, the any-device choice and remove each send the whole list", () => {
  const changes = [];
  const removed = [];
  const page = net.networkView(status(), handlers({ onChange: (c) => changes.push(c), onRemove: (d) => removed.push(d.address) }));
  const toggle = page.querySelector("input[id=\"net-enabled\"]");
  toggle.checked = false;
  toggle.dispatchEvent({ type: "change" });
  const anyHome = page.querySelector("input[id=\"net-any\"]");
  anyHome.checked = true;
  anyHome.dispatchEvent({ type: "change" });
  assert.deepEqual(changes, [{ enabled: false }, { any_home_device: true }]);
  page.querySelectorAll("button").find((b) => b.textContent === "Remove").click();
  assert.deepEqual(removed, ["10.44.0.25"]);
  const st = status();
  assert.deepEqual(net.accessBody(st, { enabled: false }),
    { enabled: false, any_home_device: false, devices: [{ address: "10.44.0.25", label: "panel" }] });
  assert.deepEqual(net.accessBody(st, { devices: [] }), { enabled: true, any_home_device: false, devices: [] });
});

test("add this device is offered only where it makes sense", () => {
  const findAdd = (page) => page.querySelectorAll("button").find((b) => b.textContent === "Add this device");
  assert.equal(findAdd(net.networkView(status(), handlers())).hasAttribute("disabled"), false);
  const host = net.networkView(status({ this_device: { address: "172.18.0.1", is_engine_host: true, allowed: false } }), handlers());
  assert.equal(findAdd(host).hasAttribute("disabled"), true);
  assert.ok(host.textContent.includes("You are on the engine's own computer."));
  const locked = net.networkView(status({ can_change: false }), handlers());
  assert.equal(findAdd(locked).hasAttribute("disabled"), true);
  assert.ok(locked.textContent.includes("can be changed once the protection is installed"));
});

test("an address typed by hand is checked before it is sent", () => {
  for (const ok of ["10.44.0.25", "192.0.2.1", "10.44.0.0/24"]) assert.equal(net.looksLikeAddress(ok), true, ok);
  for (const bad of ["", "phone", "10.44.0.256", "10.44.0.25; reboot", "10.44.0/24"]) assert.equal(net.looksLikeAddress(bad), false, bad);
});

test("About says where the engine is reachable, by name, with today's address", () => {
  const yes = about.lanRow({ shared: true, url: "http://scaffold.local:8000", address: "10.44.0.42",
                             address_url: "http://10.44.0.42:8000", name_ok: true });
  assert.ok(yes.textContent.includes("Reachable on your network at http://scaffold.local:8000 (currently 10.44.0.42)."));
  assert.equal(yes.querySelectorAll("button").length, 2);
  const broken = about.lanRow({ shared: true, url: "http://scaffold.local:8000", address: "10.44.0.42",
                                address_url: "http://10.44.0.42:8000", name_ok: false });
  assert.ok(broken.textContent.includes("use http://10.44.0.42:8000"));
  assert.ok(about.lanRow({ shared: false }).textContent.includes("Only this computer can use the engine"));
});
