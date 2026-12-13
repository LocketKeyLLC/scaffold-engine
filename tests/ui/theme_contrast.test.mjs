// §17.2761 (review-1212 clients3-12) — every text-colour token clears WCAG 1.4.3 AA (4.5:1) on every
// surface token, in the dark theme and in BOTH light blocks (the media query and [data-theme=light]).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const css = readFileSync(new URL("../../app/ui/static/app.css", import.meta.url), "utf8");

function tokens(start) {
  const i = css.indexOf(start);
  assert.ok(i >= 0, `no block ${start}`);
  const j = css.indexOf("{", i), k = css.indexOf("}", j);
  return Object.fromEntries([...css.slice(j, k).matchAll(/--([\w-]+):\s*(#[0-9a-fA-F]{6})\b/g)].map((m) => [m[1], m[2]]));
}
function lum(h) {
  const f = (c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
  const [r, g, b] = [1, 3, 5].map((i) => f(parseInt(h.slice(i, i + 2), 16) / 255));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };

const TEXT = ["text", "text-dim", "text-faint", "ok", "warn", "err", "accent", "run", "purple"];
const SURFACES = ["bg", "bg-elev", "bg-elev-2", "bg-inset"];
const dark = tokens(":root {");
const themes = {
  dark,
  "light (OS)": { ...dark, ...tokens(':root:not([data-theme="dark"]) {') },
  "light (forced)": { ...dark, ...tokens(':root[data-theme="light"] {') },
};

test("each text token is >= 4.5:1 on each surface in every theme", () => {
  const fails = [];
  for (const [name, t] of Object.entries(themes)) {
    for (const fg of TEXT) for (const bg of SURFACES) {
      assert.ok(t[fg] && t[bg], `${name}: missing --${fg} or --${bg}`);
      const r = ratio(t[fg], t[bg]);
      if (r < 4.5) fails.push(`${name}: --${fg} ${t[fg]} on --${bg} ${t[bg]} = ${r.toFixed(2)}`);
    }
  }
  assert.deepEqual(fails, []);
});

test("the two light blocks stay identical", () => {
  assert.deepEqual(tokens(':root:not([data-theme="dark"]) {'), tokens(':root[data-theme="light"] {'));
});
