// §17.2762 (review-1212 clients3-13) — the command palette is a modal dialog holding an APG combobox:
// listbox/option roles, aria-activedescendant follows the arrows, focus returns to the opener on close.
import { test } from "node:test";
import assert from "node:assert/strict";

const win = new EventTarget();
win.location = { hash: "" };
win.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.window = win;
globalThis.location = win.location;
const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { el } = await import("../../app/ui/static/util.js");
const { mountCommandPalette } = await import("../../app/ui/static/command_palette.js");

function keydown(key, extra = {}) {
  const e = new Event("keydown", { cancelable: true });
  Object.assign(e, { key, metaKey: false, ctrlKey: false, ...extra });
  win.dispatchEvent(e);
}

test("open → dialog + combobox + listbox; arrows move aria-activedescendant; Escape returns focus", () => {
  const opener = el("button", { text: "Search" });
  document.body.append(opener);
  opener.focus();
  mountCommandPalette();
  win.dispatchEvent(new Event("scaffold:palette"));

  const panel = document.body.querySelector(".cmdk-panel");
  const input = document.body.querySelector(".cmdk-input");
  const list = document.body.querySelector(".cmdk-list");
  assert.equal(panel.getAttribute("role"), "dialog");
  assert.equal(panel.getAttribute("aria-modal"), "true");
  assert.equal(panel.getAttribute("aria-label"), "Command palette");
  assert.equal(input.getAttribute("role"), "combobox");
  assert.equal(input.getAttribute("aria-expanded"), "true");
  assert.equal(input.getAttribute("aria-controls"), list.id);
  assert.equal(list.getAttribute("role"), "listbox");
  assert.equal(document.activeElement, input, "focus moves into the input");

  const opts = list.querySelectorAll(".cmdk-item");
  assert.ok(opts.length >= 2, "the page list renders as options");
  assert.ok(opts.every((o) => o.getAttribute("role") === "option" && o.id));
  assert.equal(input.getAttribute("aria-activedescendant"), opts[0].id);
  assert.equal(opts[0].getAttribute("aria-selected"), "true");

  keydown("ArrowDown");
  assert.equal(input.getAttribute("aria-activedescendant"), opts[1].id);
  assert.equal(opts[1].getAttribute("aria-selected"), "true");
  assert.equal(opts[0].getAttribute("aria-selected"), "false");

  keydown("Escape");
  assert.equal(input.getAttribute("aria-expanded"), "false");
  assert.equal(document.activeElement, opener, "focus goes back to what opened the palette");
});
