// §17.2716/§17.2717 (review-1212 clients-14, clients3-11) — every form
// control and icon-only button the SPA builds has an accessible name.
//
// A static scan of the real view sources (not a mock): each
// el("input"|"select"|"textarea", { … }) call must carry aria-label,
// aria-labelledby, or an id (paired with a <label for>, see util.labelled /
// plan.field). Checkboxes and radios are exempt only when they sit inside an
// el("label", …) call — the scan checks that too. Each el("button", …) whose
// text is a lone symbol (↑, ↓, ✕, …) must carry aria-label.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";

const ROOT = new URL("../../app/ui/static/", import.meta.url);
const FILES = [
  ...readdirSync(new URL("views/", ROOT)).filter((f) => f.endsWith(".js")).map((f) => `views/${f}`),
  "app.js", "components.js", "command_palette.js",
];

/** Return the text of the balanced {...} starting at `i` (s[i] === "{"). */
function balanced(s, i) {
  let depth = 0, q = null;
  for (let j = i; j < s.length; j++) {
    const c = s[j];
    if (q) { if (c === "\\") j++; else if (c === q) q = null; continue; }
    if (c === '"' || c === "'" || c === "`") { q = c; continue; }
    if (c === "{") depth++;
    else if (c === "}") { depth--; if (depth === 0) return s.slice(i, j + 1); }
  }
  return s.slice(i);
}

/** Every el("<tag>", {attrs}) call in `src`: [{tag, attrs, at}] */
export function elCalls(src, tags) {
  const out = [];
  const re = new RegExp(`el\\(\\s*"(${tags.join("|")})"\\s*,\\s*\\{`, "g");
  let m;
  while ((m = re.exec(src))) {
    const brace = m.index + m[0].length - 1;
    out.push({ tag: m[1], attrs: balanced(src, brace), at: m.index });
  }
  return out;
}

const named = (attrs) => /["']?aria-label(ledby)?["']?\s*:/.test(attrs) || /(^|[{,\s])id\s*:/.test(attrs);

/** Is offset `at` inside the argument list of an el("label", …) call? */
function insideLabel(src, at) {
  const re = /el\(\s*"label"\s*,/g;
  let m;
  while ((m = re.exec(src)) && m.index < at) {
    // walk the parens of this el("label", …) call
    let depth = 0, q = null, end = src.length;
    for (let j = m.index + 2; j < src.length; j++) {
      const c = src[j];
      if (q) { if (c === "\\") j++; else if (c === q) q = null; continue; }
      if (c === '"' || c === "'" || c === "`") { q = c; continue; }
      if (c === "(") depth++;
      else if (c === ")") { depth--; if (depth === 0) { end = j; break; } }
    }
    if (at > m.index && at < end) return true;
  }
  return false;
}

/** `const X = el("input", …)` later passed as field("Label", X, …) — plan.field() gives it id + <label for>. */
function passedToField(src, at) {
  const m = /(?:const|let)\s+(\w+)\s*=\s*$/.exec(src.slice(Math.max(0, at - 80), at));
  return !!m && new RegExp(`\\bfield\\(\\s*"[^"]*"\\s*,\\s*${m[1]}\\b`).test(src);
}

export function unnamedControls(src) {
  const bad = [];
  for (const c of elCalls(src, ["input", "select", "textarea"])) {
    if (/type:\s*"(hidden|file)"/.test(c.attrs)) continue;
    if (named(c.attrs)) continue;
    if (passedToField(src, c.at)) continue;
    if (/type:\s*(?:"(checkbox|radio)"|[^,}]*"checkbox")/.test(c.attrs) && insideLabel(src, c.at)) continue;
    bad.push(c);
  }
  return bad;
}

const ICON_ONLY = /text:\s*"([↑↓←→✕×✎⋯…+−↻⟳▲▼]|✕)"/;
export function iconOnlyButtons(src) {
  return elCalls(src, ["button"]).filter((c) => ICON_ONLY.test(c.attrs) && !/aria-label/.test(c.attrs));
}

const lineOf = (src, at) => src.slice(0, at).split("\n").length;

// The producer itself, on a fake DOM: plan.field() ties its <label> to the control.
const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { field, moveLabel } = await import("../../app/ui/static/views/plan.js");
const { el } = await import("../../app/ui/static/util.js");

test("plan.field() points the label at the control and describes it with the hint", () => {
  const a = el("input", { class: "input" });
  const b = el("textarea", { class: "input" });
  const fa = field("Title", a);
  const fb = field("What this step does", b, "One or two sentences.");
  const [la, lb] = [fa.querySelector("label"), fb.querySelector("label")];
  assert.ok(a.id && b.id && a.id !== b.id, "each control gets its own id");
  assert.equal(la.getAttribute("for"), a.id);
  assert.equal(lb.getAttribute("for"), b.id);
  assert.equal(b.getAttribute("aria-describedby"), fb.querySelector(".node-field-hint").id);
  const composite = el("div", {});
  assert.equal(field("Comes after", composite).querySelector("label").getAttribute("for"), null,
    "a composite is not a labelable element — it names its own controls");
});

test("reorder buttons name the step they move", () => {
  assert.equal(moveLabel("T3", "Install Jellyfin", "up"), "Move T3 Install Jellyfin up");
  assert.equal(moveLabel("T4", "", "down"), "Move T4 down");
});

test("the scan bites: it flags an unnamed control and an icon-only button, and passes named ones", () => {
  const src = [
    'el("input", { class: "input", placeholder: "topic" })',
    'el("select", { class: "input", "aria-label": "Depth" })',
    'el("textarea", { id: fid, rows: 3 })',
    'el("label", {}, el("input", { type: "checkbox" }), " keep")',
    'el("input", { type: "checkbox" })',
    'el("button", { class: "btn", text: "↑" })',
    'el("button", { class: "btn", text: "↓", "aria-label": "Move T1 down" })',
    'const titleIn = el("input", { class: "input" }); field("Title", titleIn);',
    'const loose = el("input", { class: "input" }); field("Title", other);',
  ].join("\n");
  assert.deepEqual(unnamedControls(src).map((c) => lineOf(src, c.at)), [1, 5, 9]);
  assert.deepEqual(iconOnlyButtons(src).map((c) => lineOf(src, c.at)), [6]);
});

test("every SPA form control has an accessible name", () => {
  const misses = [];
  for (const f of FILES) {
    let src;
    try { src = readFileSync(new URL(f, ROOT), "utf8"); } catch { continue; }
    for (const c of unnamedControls(src)) misses.push(`${f}:${lineOf(src, c.at)} ${c.attrs.slice(0, 80).replace(/\s+/g, " ")}`);
  }
  assert.deepEqual(misses, [], `controls with no aria-label / aria-labelledby / id+<label for>:\n${misses.join("\n")}`);
});

test("every icon-only button has an aria-label", () => {
  const misses = [];
  for (const f of FILES) {
    let src;
    try { src = readFileSync(new URL(f, ROOT), "utf8"); } catch { continue; }
    for (const c of iconOnlyButtons(src)) misses.push(`${f}:${lineOf(src, c.at)} ${c.attrs.slice(0, 80)}`);
  }
  assert.deepEqual(misses, [], misses.join("\n"));
});
