// §17.3056 — the Templates tab (Knowledge) and "Save as template" on a completed job: where they live, and the pure
// helpers the Run-with-parameters form, the diff card and the run history read.
import { test } from "node:test";
import assert from "node:assert/strict";
import { PAGES, placeOf } from "../../app/ui/static/nav.js";
import { TABS, resolveTab } from "../../app/ui/static/views/knowledge.js";
import { diffLines, missingParams, runParams, successText, templateSavable } from "../../app/ui/static/views/templates.js";

const PARAMS = [
  { name: "MEDIA_PASSWORD", type: "secret", default: null, required: true, secret: true },
  { name: "JELLYFIN_IP", type: "ip", default: "10.73.4.21", required: false, secret: false },
  { name: "PORT_1", type: "port", default: "8096", required: false, secret: false },
  { name: "LIBRARY_PATH", type: "string", default: null, required: true, secret: false },
];

test("Templates is a Knowledge tab reachable from #/templates and the palette", () => {
  assert.ok(TABS.some(([k]) => k === "templates"));
  assert.equal(resolveTab("templates"), "templates");
  assert.equal(placeOf("/templates"), "knowledge");
  assert.equal(placeOf("/templates/0b7c4e2a-6f1d-4c3e-9a8b-5d2e1f0a9c87/2"), "knowledge");
  assert.ok(PAGES.some((p) => p.id === "knowledge-templates" && !p.adminOnly));
});

test("the Run form sends only changed non-secret values and never a secret", () => {
  const values = { MEDIA_PASSWORD: "typed-anyway", JELLYFIN_IP: " 10.73.9.40 ", PORT_1: "8096", LIBRARY_PATH: "/srv/m" };
  assert.deepEqual(runParams(PARAMS, values), { JELLYFIN_IP: "10.73.9.40", LIBRARY_PATH: "/srv/m" });
  assert.deepEqual(runParams(PARAMS, {}), {});
});

test("a required parameter with no default and no value is named before anything is sent", () => {
  assert.deepEqual(missingParams(PARAMS, { JELLYFIN_IP: "" }), ["LIBRARY_PATH"]);
  assert.deepEqual(missingParams(PARAMS, { LIBRARY_PATH: "/srv/m" }), []);
});

test("the diff reads as lines in order; identical versions read as none", () => {
  const d = { nodes_added: ["T6"], nodes_removed: ["T3"], parameters_added: ["LIBRARY_PATH"], parameters_removed: [],
    parameters_changed: [], edges_added: [["T2", "T6"]], edges_removed: [["T2", "T3"], ["T3", "T5"]], brief_diff: "x",
    input_text_diff: "", nodes_changed: [{ node_key: "T5", fields: ["depends_on", "prompt_template"] }] };
  assert.deepEqual(diffLines(d), ["Steps added: T6", "Steps removed: T3", "Step T5 changed: depends_on, prompt_template",
    "+ T2 → T6", "− T2 → T3", "− T3 → T5", "Parameters added: LIBRARY_PATH", "The brief changed"]);
  assert.deepEqual(diffLines({ nodes_added: [], nodes_removed: [], nodes_changed: [], edges_added: [], edges_removed: [] }), []);
});

test("run history success reads as finished runs, not all runs", () => {
  assert.equal(successText({ completed: 2, failed: 1, cancelled: 0, success_rate: 2 / 3 }), "2 of 3 (67%)");
  assert.equal(successText({ completed: 0, failed: 0, cancelled: 0, success_rate: null }), "no finished runs");
});

test("Save as template is offered only on a completed job that has a plan", () => {
  assert.equal(templateSavable({ status: "completed", node_count: 4 }), true);
  assert.equal(templateSavable({ status: "completed", node_count: 0 }), false);
  assert.equal(templateSavable({ status: "executing", node_count: 4 }), false);
  assert.equal(templateSavable(null), false);
});
