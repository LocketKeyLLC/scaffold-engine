// §17.3133 — Settings › Scorecard: the published eval scorecard (GET /scorecard, §17.3131 — docs/scorecard.json as
// baked into this engine's image). Measured suites list each metric's value, 95% interval, n and the previous run's
// value with the change; not-measured metrics and suites say why. The header names the run, the engine commit it
// measured (compared with the commit this engine runs) and the eval host; docs/SCORECARD.md in the repository holds
// the reproduction commands, and each suite shows its own. Admin and user alike may view (read-only).
import * as api from "../api.js";
import { el, mount, fmtDate } from "../util.js";
import { emptyState, errorPanel, loading } from "../components.js";
import { commitRelation } from "../engine_build.js";

const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v.toFixed(3) : "—");

/** "0.851 – 1.000", the run's note when it computed no interval (n too small), else "—". */
export function intervalText(m) {
  if (m && m.ci && typeof m.ci.low === "number") return `${num(m.ci.low)} – ${num(m.ci.high)}`;
  return (m && m.ci_note) || "—";
}

/** Signed change from the previous run: "+0.019", "-0.019", "0.000"; null without a previous run. */
export function changeOf(m) {
  if (!m || !m.previous || typeof m.previous.value !== "number" || typeof m.value !== "number") return null;
  const d = Math.round((m.value - m.previous.value) * 1000) / 1000;
  return d === 0 ? "0.000" : `${d > 0 ? "+" : "-"}${Math.abs(d).toFixed(3)}`;
}

/** "0.992 (-0.019) 2026-12-15", or "first run". */
export function previousText(m) {
  const ch = changeOf(m);
  if (ch == null) return "first run";
  const day = (m.previous.measured_at || "").slice(0, 10);
  return `${num(m.previous.value)} (${ch})${day ? ` ${day}` : ""}`;
}

/** Split the suites the way the published page does: measured rows (each metric, measured or with its reason)
 *  and the suites that were not measured at all, with their reason. */
export function partition(card) {
  const suites = (card && card.suites) || [];
  return {
    measured: suites.filter((s) => s.status === "measured"),
    notMeasured: suites.filter((s) => s.status !== "measured"),
  };
}

/** The run header lines — when, which nightly, its outcome, which commit (vs this engine), the eval host. */
export function runLines(card, engine) {
  const run = (card && card.run) || {};
  const lines = [];
  lines.push(["Measured", run.measured_at ? `${fmtDate(run.measured_at)}${run.nightly_run ? ` (nightly run ${run.nightly_run})` : ""}` : "not recorded"]);
  if (run.nightly_ok === false) lines.push(["Nightly outcome", `failed: ${(run.failed_steps || []).join(", ") || "a step"}`]);
  else if (run.nightly_ok === true) lines.push(["Nightly outcome", "every step passed"]);
  const rel = commitRelation(run.engine_commit, engine && engine.commit);
  lines.push(["Engine commit", rel.text]);
  if (run.hardware) lines.push(["Eval host", run.hardware]);
  const method = (card && card.method) || {};
  if (method.confidence) lines.push(["Intervals", `${Math.round(method.confidence * 100)}% — ${method.proportion_interval} for proportions, ${method.mean_interval} for means; none below n = ${method.min_n_for_interval}`]);
  return { lines, commitSame: rel.same };
}

function metricRow(suite, m, first, span) {
  const cells = [];
  if (first) cells.push(el("th", { scope: "rowgroup", rowspan: String(span), class: "sc-suite" },
    el("div", { text: suite.title }),
    el("div", { class: "faint mono", text: suite.reproduce })));
  if (m.status !== "measured") {
    return el("tr", { class: "sc-row sc-not-measured" }, ...cells,
      el("td", { text: m.label }), el("td", { class: "dim", text: "not measured" }),
      el("td", { class: "dim", colspan: "3", text: m.reason || "" }));
  }
  const ch = changeOf(m);
  return el("tr", { class: "sc-row" }, ...cells,
    el("td", { text: m.label }),
    el("td", { class: "mono", text: num(m.value) }),
    el("td", { class: "mono", text: intervalText(m) }),
    el("td", { class: "mono", text: m.n == null ? "—" : String(m.n) }),
    el("td", { class: "mono" + (ch && ch.startsWith("-") ? " sc-down" : ch && ch.startsWith("+") ? " sc-up" : ""), text: previousText(m) }));
}

/** The whole scorecard for a GET /scorecard body and the running engine's identity (exported for the node lane). */
export function scorecardView(card, engine) {
  const { measured, notMeasured } = partition(card);
  const { lines, commitSame } = runLines(card, engine);
  const header = el("dl", { class: "card card-pad sc-run" },
    ...lines.flatMap(([k, v]) => [el("dt", { text: k }),
      el("dd", { class: k === "Engine commit" && commitSame === false ? "sc-warn" : "", text: v })]));
  const body = el("tbody", {});
  for (const s of measured) {
    const ms = s.metrics || [];
    ms.forEach((m, i) => body.append(metricRow(s, m, i === 0, ms.length)));
  }
  const results = el("table", { class: "table sc-table" },
    el("caption", { class: "sr-only", text: "Measured suites" }),
    el("thead", {}, el("tr", {}, ...["Suite", "Metric", "Value", "95% interval", "n", "Previous (change)"].map((h) => el("th", { scope: "col", text: h })))),
    body);
  const skipped = notMeasured.length
    ? el("table", { class: "table sc-table sc-skipped" },
        el("caption", { class: "sr-only", text: "Suites not measured" }),
        el("thead", {}, el("tr", {}, el("th", { scope: "col", text: "Suite" }), el("th", { scope: "col", text: "Why not measured" }), el("th", { scope: "col", text: "Run it" }))),
        el("tbody", {}, ...notMeasured.map((s) => el("tr", { class: "sc-row sc-not-measured" },
          el("th", { scope: "row", text: s.title }), el("td", { text: s.reason || "" }), el("td", { class: "faint mono", text: s.reproduce || "" })))))
    : null;
  return el("div", { class: "sc" },
    header,
    el("h2", { class: "sc-h", text: "Measured" }),
    measured.length ? el("div", { class: "table-wrap" }, results) : el("p", { class: "dim", text: "No suite was measured in this run." }),
    skipped ? el("h2", { class: "sc-h", text: "Not measured" }) : null,
    skipped ? el("div", { class: "table-wrap" }, skipped) : null,
    el("p", { class: "dim sc-repro", text: "To reproduce a number, run the suite's command from a checkout; docs/SCORECARD.md in the repository is this scorecard's published copy and lists the same commands." }));
}

export default function scorecard(container, params, opts = {}) {
  let disposed = false;
  const lede = el("p", { class: "dim hub-lede", text: "How the engine scores on its own evaluation suites — the scorecard published with this build. Read-only." });
  mount(container, lede, loading("Loading the scorecard…"));
  const load = async () => {
    try {
      const [card, who] = await Promise.all([api.get("/scorecard"), api.whoami().catch(() => api.principal())]);
      if (disposed) return;
      mount(container, lede, scorecardView(card, who && who.engine));
    } catch (e) {
      if (disposed) return;
      if (e && e.status === 404) {
        mount(container, lede, emptyState({ icon: "◔", title: "No scorecard in this build", body: (e.detail && String(e.detail)) || e.message }));
      } else {
        mount(container, lede, errorPanel(e, load));
      }
    }
  };
  load();
  return () => { disposed = true; };
}
