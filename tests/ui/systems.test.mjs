// §17.2309 — Your systems: the page model is pure.
import { test } from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { _m: new Map(), getItem(k) { return this._m.get(k) ?? null; }, setItem(k, v) { this._m.set(k, v); }, removeItem(k) { this._m.delete(k); } };
const mk = () => ({ appendChild() {}, append() {}, remove() {}, setAttribute() {}, addEventListener() {}, removeEventListener() {},
  querySelector: () => null, querySelectorAll: () => [], classList: { add() {}, remove() {}, toggle() {} }, style: {}, dataset: {}, children: [], insertBefore() {} });
globalThis.document = { createElement: mk, createTextNode: mk, createDocumentFragment: mk, querySelector: () => null, querySelectorAll: () => [],
  addEventListener() {}, removeEventListener() {}, body: mk(), documentElement: mk() };
globalThis.window = { location: { hash: "" }, addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, matchMedia: () => ({ matches: false, addEventListener() {} }) };

const { systemsModel } = await import("../../app/ui/static/views/systems.js");

test("running guests first, then by id; the summary counts what is reachable", () => {
  const m = systemsModel({ runner: "pve-runner", guests: [
    { id: "109", status: "stopped", services: [] },
    { id: "111", status: "running", services: [{ name: "caddy", port: 443, url: "http://192.168.50.31:443" }, { name: "node", port: 3000, url: "", local_only: true }] },
    { id: "102", status: "running", services: [{ name: "Prowlarr", port: 9696, url: "http://192.168.50.22:9696" }] },
  ] });
  assert.deepEqual(m.guests.map((g) => g.id), ["102", "111", "109"]);
  assert.equal(m.summary, "3 guests (2 running) · 3 services listening, 2 reachable on your network");
});

test("an empty or unreadable host has no summary and carries the unread reasons", () => {
  const m = systemsModel({ guests: [], unread: ["the host's guest lists could not be read"] });
  assert.equal(m.summary, "");
  assert.deepEqual(m.unread, ["the host's guest lists could not be read"]);
  assert.equal(systemsModel(null).guests.length, 0);
});
