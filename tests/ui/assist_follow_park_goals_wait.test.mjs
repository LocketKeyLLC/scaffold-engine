// §17.2199 — the Follow view shows what the engine kept: parked steps (with the reason and a way back),
// what each paste has proven, and how long a turn usually takes. The renderers are pure; pin them here.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const A = await import("../../app/ui/static/views/assist.js");
const P = await import("../../app/ui/static/palette_actions.js");

const many = (n, status = "committed") => Array.from({ length: n }, (_, i) => ({ node_key: `T${i + 1}`, title: `Step ${i + 1}`, step_status: status }));

test("a parked step is its own state on the rail and is never folded away", () => {
  const steps = [
    ...many(6),
    { node_key: "T37", title: "Forward port 443", step_status: "skipped", parked: { reason: "the router only lets me set DNS", at: "2026-12-05T10:00:00Z" } },
    { node_key: "T38", title: "Install Caddy", step_status: "skipped", parked: null },
    { node_key: "T39", title: "Open the panel", step_status: "presented" },
    { node_key: "T40", title: "Later", step_status: "pending" },
  ];
  const m = A.railModel(steps, "T39", { keepDone: 1 });
  const shown = m.done.map((r) => r.node_key);
  assert.ok(shown.includes("T37"), `parked T37 must stay visible: ${shown}`);
  assert.ok(!shown.includes("T1"));
  assert.equal(m.doneHidden, 6);                          // T1..T6 fold; the parked one is not counted as folded
  const parked = m.done.find((r) => r.node_key === "T37");
  assert.equal(parked.parked.reason, "the router only lets me set DNS");
  assert.equal(m.done.find((r) => r.node_key === "T38").parked, null);   // a plain skip stays a skip
  assert.equal(A.railStatusLabel(parked), "parked");
  assert.equal(A.railAriaLabel(parked), "T37, parked (the router only lets me set DNS) — Forward port 443");
});

test("every rail row is named by its status in words", () => {
  const steps = [
    { node_key: "T12", title: "Install Docker", step_status: "committed" },
    { node_key: "T13", title: "Skip me", step_status: "skipped" },
    { node_key: "T14", title: "Handed", step_status: "handed_off", node_status: "pending" },
    { node_key: "T15", title: "Now", step_status: "presented" },
    { node_key: "T16", title: "Next", step_status: "pending" },
  ];
  const m = A.railModel(steps, "T15");
  const all = [...m.done, m.current, ...m.ahead];
  const label = (k) => A.railAriaLabel(all.find((r) => r.node_key === k));
  assert.equal(label("T12"), "T12, done — Install Docker");
  assert.equal(label("T13"), "T13, skipped — Skip me");
  assert.equal(label("T14"), "T14, handed to the engine — Handed");
  assert.equal(label("T15"), "T15, current step — Now");
  assert.equal(label("T16"), "T16, not started — Next");
  // the view puts the label on every row and hides the emoji from readers
  const src = readFileSync(new URL("../../app/ui/static/views/assist.js", import.meta.url), "utf-8");
  assert.match(src, /"aria-label": railAriaLabel\(r\)/);
  assert.match(src, /class: "follow-step-icon", "aria-hidden": "true"/);
  assert.match(src, /sendText\(unparkCommand\(r\.node_key\)\)/);
});

test("the goal checklist: ✓ with the quote for what a paste proved, ○ for the rest", () => {
  const steps = [
    { node_key: "T36", goals: null },
    { node_key: "T37", goals: { total: 3, proven_count: 1, items: [
      { goal: "Firewall security groups exist", proven: false, proof: null, at: null },
      { goal: "GPU visible in the AI VM", proven: true, proof: "GPU 0: Tesla P40", at: "2026-12-05T10:00:00Z" },
      { goal: "Control panel answers on 3001", proven: false, proof: null, at: null },
    ] } },
  ];
  const g = A.goalChecklist(steps, "T37");
  assert.equal(g.title, "T37: what your pastes have shown (1 of 3)");
  assert.deepEqual(g.items.map((i) => i.proven), [false, true, false]);
  assert.equal(g.items[1].proof, "GPU 0: Tesla P40");
  assert.equal(A.goalChecklist(steps, "T36"), null);
  assert.equal(A.goalChecklist(steps, "T99"), null);
  assert.equal(A.goalChecklist(null, "T37"), null);
  steps[1].goals.items.forEach((i) => { i.proven = true; i.proof = "x".repeat(8); });
  assert.equal(A.goalChecklist(steps, "T37").title, "T37: every goal shown (3 of 3)");
});

test("the expected wait is said in words, per kind, and fails soft", () => {
  const ew = { p50_ms: { guide: 31336, submit: 53316, fix: 60717, verify_state: 137698, message: 50560 }, default_ms: 42732, source: "measured" };
  assert.equal(A.expectedWaitHint(ew, "submit", 10000), "usually about a minute for a paste");
  assert.equal(A.expectedWaitHint(ew, "guide", 10000), "usually about 30 seconds for a walkthrough");
  assert.equal(A.expectedWaitHint(ew, "verify_state", 10000), "usually about 2½ minutes for a state check");
  assert.equal(A.expectedWaitHint(ew, "message", 0), "usually about a minute for a message");
  assert.equal(A.expectedWaitHint(ew, "zz_unknown", 0), "usually about 45 seconds for a turn");   // the overall median
  assert.equal(A.expectedWaitHint(ew, null, 0), "usually about 45 seconds for a turn");
  // well past the usual while the engine still reports in: say so, without telling them to kill it
  assert.equal(A.expectedWaitHint(ew, "submit", 120000, true),
    "longer than usual (usually about a minute for a paste) — the engine is still reporting in");
  assert.equal(A.expectedWaitHint(ew, "submit", 120000, false), "usually about a minute for a paste");
  assert.equal(A.expectedWaitHint(null, "submit", 0), "");
  assert.equal(A.expectedWaitHint({ p50_ms: {}, default_ms: 0 }, "submit", 0), "");
  assert.equal(A.fmtAbout(90000), "about a minute and a half");
  assert.equal(A.fmtAbout(240000), "about 4 minutes");
  assert.equal(A.fmtAbout(2000), "about 5 seconds");
});

test("the menu's commands are the phrases the server routes", () => {
  assert.equal(A.PARK_COMMAND, "park this");
  // §17.2204 — the dialog's reason rides with the request; a blank keeps the bare command
  assert.equal(A.parkCommand("  the router only lets\n me set DNS "), "park this — the router only lets me set DNS");
  assert.equal(A.parkCommand(""), "park this");
  assert.equal(A.parkCommand(null), "park this");
  assert.equal(A.parkCommand("x".repeat(500)).length, "park this — ".length + 400);
  assert.equal(A.unparkCommand("ADD4"), "unpark ADD4");
  assert.equal(A.addStepCommand("  open port 8096\n on the firewall "), "add a step to open port 8096 on the firewall");
  assert.equal(A.addStepCommand("add a step to open port 8096"), "add a step to open port 8096");   // not doubled
  assert.equal(A.addStepCommand("   "), "");
  assert.equal(A.addStepCommand(null), "");
  for (const l of ["⏸ Park this step…", "➕ Add a step…"]) assert.ok(A.ASSIST_HELP.controls[l], `${l} has no help`);
});

test("the palette offers the open view's actions and drops them when it unmounts", () => {
  const ran = [];
  const off = P.registerPaletteActions([
    { label: "⏸ Park this step…", hint: "this step", run: () => ran.push("park") },
    { label: "no run" },
  ]);
  assert.deepEqual(P.paletteActions().map((a) => a.label), ["⏸ Park this step…"]);
  P.paletteActions()[0].run();
  assert.deepEqual(ran, ["park"]);
  off();
  assert.deepEqual(P.paletteActions(), []);
  // every verb the walkthrough offers the palette is a real, explained control
  for (const l of A.PALETTE_VERBS) assert.ok(A.ASSIST_HELP.controls[l], `${l} is not a verb with help`);
  const pal = readFileSync(new URL("../../app/ui/static/command_palette.js", import.meta.url), "utf-8");
  assert.match(pal, /paletteActions\(\)/);
});
