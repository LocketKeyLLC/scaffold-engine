// Compiled output viewer. Renders a job's final deliverable (compiled_output)
// plus each node's output, with copy + download. Sources the deliverable from
// GET /logs/{id}?include_compiled=true&include_output=true and job metadata from
// GET /jobs/{id}.
import * as api from "../api.js";
import { jobStore } from "../store.js";
import { el, mount, mdToHtml, copy, timeAgo, errText } from "../util.js";
import { statusBadge, loading, errorPanel, toast, emptyState, saveSelect } from "../components.js";
import { deliverableLabel } from "../vocab.js";

function download(filename, textContent) {
  const blob = new Blob([textContent], { type: "text/markdown" });
  const url = URL.createObjectURL(blob);
  const a = el("a", { href: url, download: filename });
  document.body.append(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

// §17.2304 — Pure: the document's outline (h1–h3, the levels mdToHtml
// renders), skipping fenced code exactly as the renderer does, so entry i is
// the i-th rendered h1/h2/h3. A long deliverable gets a contents column.
export const OUTLINE_MIN = 4;
export function outlineOf(markdown) {
  const out = [];
  let fenced = false;
  for (const line of String(markdown || "").split("\n")) {
    if (/^```/.test(line)) { fenced = !fenced; continue; }
    if (fenced) continue;
    const m = /^(#{1,3}) (.*)$/.exec(line);
    if (m) out.push({ level: m[1].length, text: m[2].replace(/\*\*|`/g, "").trim() });
  }
  return out;
}

// §17.2304 — the step list under a long job: searchable, first STEP_PAGE shown.
export const STEP_PAGE = 50;

// §17.2311 — "Keep checking this": a finished job's own checks re-run on a schedule (push when one fails).
export const CHECK_EVERY = [[0, "Don't re-check"], [6, "Re-check every 6 hours"], [24, "Re-check daily"], [168, "Re-check weekly"]];

/** Pure: the last result in one line. */
export function checkSummary(st) {
  if (!st) return "";
  if (!st.checks) return "This job recorded no checks the engine can re-run.";
  const r = st.last_result;
  if (!r) return `${st.checks} check${st.checks === 1 ? "" : "s"} from this job can be re-run.`;
  if (r.note && !r.held && !(r.failed || []).length) return `Not checked: ${r.note}.`;
  const parts = [`${r.held} held`];
  if ((r.failed || []).length) parts.push(`${r.failed.length} failed (${r.failed.map((f) => f.node_key).join(", ")})`);
  if (r.unread) parts.push(`${r.unread} not read`);
  return parts.join(" · ");
}

export function keepCheckingCard(jobId) {
  const sel = el("select", { class: "input input-sm", "aria-label": "Keep checking this" },
    ...CHECK_EVERY.map(([h, label]) => el("option", { value: String(h), text: label })));
  const line = el("span", { class: "faint keep-line" });
  const when = el("span", { class: "faint keep-when" });
  const fails = el("ul", { class: "keep-fails" });
  const runBtn = el("button", { class: "btn btn-sm", text: "Run checks now" });
  let confirmed = null;
  function show(st) {
    confirmed = String(st.every_hours || 0);
    sel.value = confirmed;
    line.textContent = checkSummary(st);
    when.textContent = st.last_run ? `Last checked ${timeAgo(st.last_run)}` : "";
    runBtn.disabled = !st.checks;
    mount(fails, ...((st.last_result && st.last_result.failed) || []).map((f) =>
      el("li", {}, el("span", { class: "mono", text: f.node_key }), el("span", { text: ` ${f.title} — ${f.reason}` }))));
  }
  // §17.2719 — a failed save restores the last confirmed cadence (saveSelect).
  sel.addEventListener("change", () => saveSelect(sel, () => confirmed,
    (v) => api.post(`/jobs/${jobId}/keep_checking`, { every_hours: Number(v) }), show));
  runBtn.addEventListener("click", async () => {
    runBtn.disabled = true; runBtn.textContent = "Checking…";
    try { show(await api.post(`/jobs/${jobId}/keep_checking/run`, {})); }
    catch (e) {
      // §17.2766 (review-1212 clients3-17) — only show() re-enabled the button, so one failed run left
      // it disabled until a reload; the checks are still there to re-run.
      runBtn.disabled = false;
      toast(`Could not run the checks: ${errText(e)}`, "err");
    }
    finally { runBtn.textContent = "Run checks now"; }
  });
  const card = el("div", { class: "card card-pad keep-card" },
    el("div", { class: "row row-wrap keep-head" }, el("strong", { text: "Keep checking this" }), sel, runBtn,
      el("span", { class: "spacer" }), when),
    el("p", { class: "faint keep-help", text: "Re-runs the checks this job's steps recorded, read-only, and sends a push if one no longer holds." }),
    line, fails);
  api.get(`/jobs/${jobId}/keep_checking`).then(show).catch((e) => {
    console.debug("keep_checking: unavailable (older server)", e);
    card.classList.add("hidden");
  });
  return card;
}

// ── Detail ───────────────────────────────────────────────────────────
// §17.859 — embedded as the job hub's Output tab (picker + standalone route
// died with the hub; the hub header carries back/compare).
export function renderOutput(container, jobId) {
  let disposed = false;
  const outlet = el("div", { class: "output-view" }, loading("Loading output…"));
  mount(container, outlet);

  (async () => {
    try {
      const [job, logs] = await Promise.all([
        jobStore.get(jobId),
        api.get(`/logs/${jobId}`, { query: { include_compiled: true, include_output: true, limit: 500 } }),
      ]);
      if (disposed) return;
      // §17.2298 — /logs pages its nodes (default 100, max 500); a 300-step
      // job listed 100 under "What each step produced". Read every page.
      const nodes = [...(logs.nodes || [])];
      while (nodes.length < (logs.node_count || 0)) {
        const more = await api.get(`/logs/${jobId}`, { query: { include_output: true, limit: 500, offset: nodes.length } });
        if (disposed) return;
        if (!(more.nodes || []).length) break;
        nodes.push(...more.nodes);
      }
      // The compiled plan opens with the engine's own "PLAN — NOT EXECUTED …
      // run /assist <id>" blockquote (shared with the CLI and OWUI, where the
      // command is right). In the console the card below carries the same
      // message with a button, so the blockquote is dropped from the RENDER
      // only — Copy and Download still give the document as the engine wrote it.
      const compiled = logs.compiled_output || "";
      const shown = compiled.replace(/^>\s*⚠️?\s*\*\*PLAN — NOT EXECUTED\.\*\*[^\n]*\n+(?:---\n+)?/u, "");
      const kind = job.deliverable_kind || logs.deliverable_kind;

      const copyBtn = el("button", {
        class: "btn btn-sm",
        text: "Copy",
        onClick: async () => toast((await copy(compiled)) ? "Copied." : "Copy failed.", ""),
      });
      const dlBtn = el("button", {
        class: "btn btn-sm",
        text: "Download",
        onClick: () => download(`${(job.title || jobId).replace(/[^\w.-]+/g, "_").slice(0, 60)}.md`, compiled),
      });

      const docMd = compiled ? el("div", { class: "md output-prose", html: mdToHtml(shown) }) : null;
      const outline = outlineOf(shown);
      let tocEl = null;
      if (docMd && outline.length >= OUTLINE_MIN) {
        const heads = [...docMd.querySelectorAll("h1, h2, h3")];
        tocEl = el("nav", { class: "output-toc", "aria-label": "Contents" },
          el("div", { class: "output-toc-h", text: "Contents" }),
          ...outline.map((o, i) => el("button", {
            class: `output-toc-item lvl-${o.level}`, type: "button", text: o.text, title: o.text,
            // a hash anchor would fight the #/ router — scroll the heading instead
            onClick: () => heads[i] && heads[i].scrollIntoView({ behavior: "smooth", block: "start" }),
          })));
      }
      const compiledBlock = compiled
        ? el("div", { class: "output-doc-wrap" + (tocEl ? " with-toc" : "") },
            el("div", { class: "card card-pad output-doc" }, docMd), tocEl)
        : emptyState({ icon: "∅", title: "No output yet", body: "This job hasn't produced a deliverable yet. What each step produced is below." });
      // A plan that is still being walked through: the compiled document says
      // "not executed" and names a CLI command — in the console the way onward
      // is the Run stage, so say so with a button.
      const unfinished = !["completed", "cancelled", "failed"].includes(job.status) && (job.node_count || 0) > 0;
      const onward = unfinished
        ? el("div", { class: "card card-pad output-onward row row-wrap" },
            el("span", { class: "dim", text: "This is the plan as it stands — the job is not finished yet." }),
            el("span", { class: "spacer" }),
            el("a", { class: "btn btn-sm btn-primary", href: `#/job/${jobId}/run`, text: "Continue the walkthrough →" }))
        : null;

      const nodeBlock = (n) => (
        el(
          "details",
          { class: "node-details" },
          el(
            "summary",
            {},
            el("span", { class: "mono", text: n.node_key }),
            el("span", { class: "node-details-title", text: n.title || "" }),
            statusBadge(n.status)
          ),
          n.output_preview
            ? el("div", { class: "md node-details-body", html: mdToHtml(n.output_preview) })
            : el("div", { class: "dim node-details-body", text: "No output." })
        )
      );
      // §17.2304 — 300 collapsed rows was a wall; search them, show the first page.
      const stepsBox = el("div", { class: "output-steps" });
      let stepQuery = "";
      let showAll = false;
      function renderSteps() {
        const q = stepQuery.trim().toLowerCase();
        const match = nodes.filter((n) => !q || `${n.node_key} ${n.title || ""}`.toLowerCase().includes(q));
        const page = showAll || q ? match : match.slice(0, STEP_PAGE);
        mount(stepsBox, ...page.map(nodeBlock),
          !match.length ? el("div", { class: "faint", text: "No steps match." }) : null,
          page.length < match.length
            ? el("button", { class: "btn btn-sm btn-ghost", text: `Show all ${match.length} steps`, onClick: () => { showAll = true; renderSteps(); } })
            : null);
      }
      renderSteps();
      const stepSearch = nodes.length > STEP_PAGE
        ? el("input", { class: "input input-sm output-step-search", placeholder: "Find a step…", "aria-label": "Find a step",
            onInput: (e) => { stepQuery = e.target.value; renderSteps(); } })
        : null;

      mount(
        outlet,
        el(
          "div",
          { class: "row row-wrap output-head" },
          // §17.2306 — the job page header right above already shows the title and
          // the status badge; repeating both here read as a second page header.
          el("h2", { class: "output-section-h output-doc-h", text: "The deliverable" }),
          kind ? el("span", { class: "tag", text: deliverableLabel(kind, job.status) }) : null,
          el("span", { class: "spacer" }),
          copyBtn,
          dlBtn
        ),
        onward,
        job.status === "completed" ? keepCheckingCard(jobId) : null,
        compiledBlock,
        nodes.length
          ? el("div", { class: "row row-wrap output-steps-head" },
              el("h3", { class: "output-section-h", text: `What each step produced (${nodes.length})` }),
              el("span", { class: "spacer" }), stepSearch)
          : null,
        nodes.length ? stepsBox : null
      );
    } catch (e) {
      if (!disposed) mount(outlet, errorPanel(e, () => renderOutput(container, jobId)));
    }
  })();

  return () => {
    disposed = true;
  };
}
