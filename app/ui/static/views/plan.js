// Plan editor — review + edit a generated DAG before execution. Reuses the
// shared graph controller (dag_render.js); the node drawer becomes an edit form
// wired to the node CRUD endpoints (PATCH/POST/DELETE/reorder/reset), with
// optimistic-lock (edit_version) 409 handling. "Execute plan" hands off to the
// execution theater. Reached via the approval gate's Approve chain.
import * as api from "../api.js";
import { jobStore } from "../store.js";
import { el, mount, moveItem, mdToHtml, errText } from "../util.js";
import { statusBadge, loading, errorPanel, toast, openDialog, askConfirm, makeClickable } from "../components.js";
import { createGraphCanvas } from "./dag_render.js";
import { startControl } from "./job_hub.js";
import { handOffAutorun } from "../storage.js";
import { postDecide, frameMoved, FRAME_MOVED_MSG } from "../decide.js";

// §17.815 — edit attribution is SERVER-derived from the API key (audit-trail
// integrity); the client no longer sends a spoofable label.

// Mirrors app/config.py VALID_TOOLS (tests/ui/plan_editor.test.mjs pins the set):
// what a step uses, in the operator's words.
export const TOOL_LABELS = {
  LLM: "The model (thinks, writes, plans)",
  Shell: "Your terminal (commands you run)",
  CodeGen: "Code generation (writes and checks code)",
  SearXNG: "Web search",
  Milvus: "The knowledge base",
  MCP: "An MCP tool",
};

// The next free step key: T<n> above every numeric T-key the plan has (engine
// insertions are ADD<n>; the two never collide). Pure, pinned by the node test.
export function nextNodeKey(keys) {
  let max = 0;
  const have = new Set(keys || []);
  for (const k of have) { const m = /^T(\d+)$/.exec(k); if (m) max = Math.max(max, Number(m[1])); }
  let n = max + 1;
  while (have.has(`T${n}`)) n += 1;
  return `T${n}`;
}

// §17.2031 — the steps that wait, directly or through others, on `key`.
function downstreamOf(key, nodes) {
  const held = new Set([key]);
  let grew = true;
  while (grew) {
    grew = false;
    for (const n of nodes || [])
      if (!held.has(n.node_key) && (n.depends_on || []).some((d) => held.has(d))) { held.add(n.node_key); grew = true; }
  }
  held.delete(key);
  return (nodes || []).filter((n) => held.has(n.node_key)).map((n) => n.node_key);
}

// §17.2031 — a step that failed its retries holds the job. §17.1572 parked it: the job went `blocked` and the graph --
// where an auto run is watched (§17.1513) -- showed a red box and nothing else; the why sat in the node's
// last_verification_reason, which /nodes never carried. Pure, pinned by tests/ui/plan_failed_step.test.mjs.
export function failedStepModel(node, jobStatus, nodes) {
  if (!node || node.status !== "failed") return null;
  const holds = downstreamOf(node.node_key, nodes);
  const stopped = ["blocked", "failed"].includes(String(jobStatus || ""));
  return {
    headline: `This step failed after its retries`
      + (holds.length ? ` and holds ${holds.length} step${holds.length === 1 ? "" : "s"} after it` : "")
      + (stopped ? " — the run stopped here." : "."),
    reason: String(node.failure_reason || "").trim() || "No reason was recorded for this failure.",
    holds,
    verbs: [
      { key: "retry", label: `↻ Retry ${node.node_key} and run`, endpoint: "/exec/retry", body: { node_key: node.node_key } },
      { key: "edit", label: "Edit the step" },
      { key: "skip", label: "Skip it", endpoint: "/skip", body: { node_key: node.node_key },
        confirm: holds.length ? `Skip ${node.node_key}? The ${holds.length} step(s) after it then run without its result.`
                              : `Skip ${node.node_key}?` },
    ],
  };
}

// §17.2031 — the failed step a stopped job opens on: the one holding the most steps (then the earliest).
export function stoppedOnKey(nodes, jobStatus) {
  if (!["blocked", "failed"].includes(String(jobStatus || ""))) return null;
  const failed = (nodes || []).filter((n) => n.status === "failed");
  if (!failed.length) return null;
  const score = (n) => downstreamOf(n.node_key, nodes).length;
  return failed.slice().sort((a, b) => score(b) - score(a) || (a.execution_order ?? 0) - (b.execution_order ?? 0))[0].node_key;
}

// §17.2256 — what the coverage critic left for the operator (job.metadata.plan_coverage): a brief requirement no step
// covers, the steps it added, or that it did not run. [] when there is nothing to say. Pure, pinned by
// tests/ui/plan_coverage_note.test.mjs.
export function coverageNotes(job) {
  const c = job && job.metadata && job.metadata.plan_coverage;
  if (!c || typeof c !== "object") return [];
  if (!c.ran) return [`The plan was not checked against what you asked for (${c.error || "the check failed"}).`];
  const out = [];
  for (const g of c.open || []) out.push(`No step covers “${g.requirement}” — you will have to do it yourself, or insert a step for it.`);
  for (const g of c.added || []) out.push(`${g.repaired_by} was added: no planned step covered “${g.requirement}”.`);
  return out;
}

// §17.2303 — a big plan opens as a LIST. Fitted to the screen, a 300-step
// graph is ~60 unreadable boxes in its first column alone; the list reads in
// execution order with status filters and search, and a row opens the same
// step drawer as a box. Small plans keep the graph as the default.
export const LIST_THRESHOLD = 40;
export const STEP_FILTERS = [["all", "All"], ["pending", "To do"], ["running", "Running"], ["failed", "Failed"], ["done", "Done"], ["skipped", "Skipped"]];

export function defaultPlanView(count) {
  return count > LIST_THRESHOLD ? "list" : "graph";
}

/** Pure: the step list's rows and per-filter counts. */
export function stepListModel(nodes, { filter = "all", query = "" } = {}) {
  const q = String(query || "").trim().toLowerCase();
  const ordered = [...(nodes || [])].sort((a, b) => (a.execution_order ?? 0) - (b.execution_order ?? 0));
  const counts = Object.fromEntries(STEP_FILTERS.map(([k]) => [k, k === "all" ? ordered.length : ordered.filter((n) => n.status === k).length]));
  const rows = ordered
    .filter((n) => filter === "all" || n.status === filter)
    .filter((n) => !q || `${n.node_key} ${n.title || ""}`.toLowerCase().includes(q))
    .map((n) => ({
      key: n.node_key, title: n.title || "(untitled)", status: n.status,
      tool: TOOL_LABELS[n.tool] || n.tool || "",
      after: (n.depends_on || []).slice(0, 3), moreAfter: Math.max(0, (n.depends_on || []).length - 3),
      reason: n.status === "failed" ? (n.failure_reason || "") : "",
    }));
  return { rows, counts };
}

/** Pure (§17.2726): the values of a form's controls, as one comparable string (text, selects, checkboxes). */
export function formSnapshot(controls) {
  return JSON.stringify((controls || []).map((c) => (c && (c.type === "checkbox" || c.type === "radio") ? !!c.checked : String((c && c.value) ?? ""))));
}

/** Pure (§17.2721): may this parked frame be answered in free text? An operator step ('yours') takes only its options. */
export function freeTextAllowed(frame) {
  return String((frame && frame.kind) || "") !== "yours";
}

/** Pure (§17.2721): the walkthrough an operator step carries (the same fields theater.showOperatorStep reads). */
export function parkedWalkthrough(frame) {
  if (!frame || String(frame.kind || "") !== "yours") return "";
  return String(frame.walkthrough || frame.part || "").trim();
}

/** Pure: the accessible name of a reorder button. */
export function moveLabel(key, title, dir) {
  return `Move ${[key, title].filter(Boolean).join(" ")} ${dir}`;
}

// §17.2717 (review-1212 clients3-11) — the label used to sit beside the
// control with no for/id, so a screen reader heard "edit text" four times.
// A form control now gets an id and the label points at it (for=), and the
// hint is its description (aria-describedby). A composite (the deps picker,
// the model field) names its own inner controls.
let fieldSeq = 0;
export function field(label, control, hint) {
  const lab = el("label", { class: "node-field-label", text: label });
  const hintEl = hint ? el("div", { class: "node-field-hint", text: hint }) : null;
  if (control && /^(INPUT|SELECT|TEXTAREA)$/.test(String(control.tagName || "").toUpperCase())) {
    if (!control.id) control.id = `plan-field-${++fieldSeq}`;
    lab.setAttribute("for", control.id);
    if (hintEl) { hintEl.id = `${control.id}-hint`; control.setAttribute("aria-describedby", hintEl.id); }
  }
  return el("div", { class: "node-field" }, lab, control, hintEl);
}

// §17.859 — embedded as the job hub's Plan tab (standalone route died with
// the hub). The read-only DAG canvas view folded in here too — this editor
// already renders the same graph via dag_render.js.
export function renderPlan(container, jobId, opts = {}) {
  let disposed = false;
  let nodes = [];
  let byKey = {};
  let jobStatus = null;
  let selectedKey = null;
  // §17.1513 — the live automation view: the frame the engine is parked on (awaiting a
  // decision), and the poll that recolours the graph while the job is still being worked.
  let parked = null;
  let firstLoad = true;
  let pollTimer = null;
  const LIVE_STATUSES = new Set(["executing", "running", "awaiting_decision", "researching", "planning"]);

  const warning = el("div", { class: "plan-warning hidden" });
  const coverage = el("div", { class: "plan-warning hidden" });     // §17.2256
  // UX overhaul — the toolbar is the plan's verbs only: how to start (the
  // split button carries the Auto/Assist choice, §17.853), fit, and the edit
  // verbs behind one menu. The stage strip above says where the job is.
  const editMenu = el("details", { class: "plan-edit-menu" },
    el("summary", { class: "btn btn-sm", text: "Edit steps ▾", "aria-label": "Edit steps", title: "Insert a step, or change the order" }),
    el("div", { class: "plan-edit-body" },
      el("button", { class: "btn btn-sm btn-ghost", text: "＋ Insert a step", onClick: () => { editMenu.open = false; guarded(openInsertDrawer)(); } }),
      el("button", { class: "btn btn-sm btn-ghost", text: "↕ Reorder steps", onClick: () => { editMenu.open = false; toggleReorder(); } }),
      el("button", { class: "btn btn-sm btn-ghost", text: "↻ Reload", onClick: () => { editMenu.open = false; load(); } })));
  const onDocClick = (e) => { if (editMenu.open && !editMenu.contains(e.target)) editMenu.open = false; };
  document.addEventListener("click", onDocClick);
  const status = (opts.job && opts.job.status) || null;
  // a plan that is already being worked (or done) has no "start" — the Run stage owns it
  const startable = !status || ["executing", "planning", "awaiting_assist", "cancelled"].includes(status);
  let view = null;            // "graph" | "list" — chosen on first load from the step count
  let listFilter = "all";
  let listQuery = "";
  const lede = el("span", { class: "dim plan-lede" });
  const fitBtn = el("button", { class: "btn btn-sm", text: "Fit", onClick: () => graph.fit() });
  const viewBtns = Object.fromEntries([["list", "☰ List"], ["graph", "⬡ Graph"]].map(([v, label]) =>
    [v, el("button", { class: "btn btn-sm seg-btn", text: label, "aria-pressed": "false", onClick: () => setView(v) })]));
  const viewToggle = el("div", { class: "seg", role: "group", "aria-label": "Plan view" }, viewBtns.list, viewBtns.graph);
  const header = el(
    "div",
    { class: "row row-wrap plan-toolbar" },
    lede,
    el("span", { class: "spacer" }),
    viewToggle,
    fitBtn,
    editMenu,
    startable ? startControl(jobId) : null
  );

  const canvas = el("div", { class: "dag-canvas" });
  const drawer = el("div", { class: "dag-drawer hidden", role: "dialog", "aria-label": "Step editor" });
  let drawerDialog = null;   // §17.1118 — focus in on open, Escape closes, focus back on close
  // §17.2726 (review-1212 clients3-23) — an open edit/insert form's unsaved-changes check (null = none).
  // Escape, ✕, a click on another step and "Insert a step" go through leaveDrawer(), which asks first.
  let dirtyCheck = null;
  async function leaveDrawer() {
    if (!dirtyCheck || !dirtyCheck()) { dirtyCheck = null; return true; }
    const ok = await askConfirm("Your changes to this step are not saved.", { title: "Discard your edits?", confirmText: "Discard", danger: true });
    if (ok) dirtyCheck = null;
    return ok;
  }
  const guarded = (fn) => async (...a) => { if (await leaveDrawer()) return fn(...a); };
  const requestOpen = guarded((node, opts) => openEditDrawer(node, opts));
  const requestClose = guarded(() => closeDrawer());
  const reorderPanel = el("div", { class: "reorder-panel hidden" });
  const listEl = el("div", { class: "step-list hidden" });
  const stage = el("div", { class: "dag-stage" }, canvas, listEl, drawer);
  // Shown only at ≤820px (CSS): plan editing is a desktop-first surface.
  const mobileNote = el(
    "div",
    { class: "mobile-note" },
    "✎ Editing the plan is easiest on a wider screen. You can still tap a node to review it."
  );
  // The explainer card, the flow guide and the brief editor that used to sit
  // above the canvas are gone from here: the stage strip says where the job
  // is, the one-line lede says what the boxes are, and the brief lives under
  // ⋯ › Details. The approval answers stay reachable there too.
  // §17.1047 — the plan change ledger: what the reconciliation triggers
  // (a confirmed fix, a decision, a note, a re-pinned value) changed in the
  // steps ahead, per step before → after, with revert where still possible.
  const changesPanel = el("div", { class: "plan-changes" });
  async function loadChanges() {
    try {
      const res = await api.get(`/jobs/${jobId}/reconciliation`);
      const entries = (res && res.entries) || [];
      if (!entries.length) { mount(changesPanel); return; }
      const label = (e) => ({ fix_confirmed: "Fix confirmed", decision: "Decision", note: "Your note", substitution: "Environment pin", model_proposed: "Proposed after a fix (you approved)" })[e.trigger] || e.trigger;
      const rows = entries.slice().reverse().map((e) => {
        const head = el("div", { class: "plan-change-head" },
          el("span", { class: "tag", text: label(e) }),
          el("span", { class: "mono", text: e.source_node_key ? ` ${e.source_node_key}` : "" }),
          el("span", { class: "faint", text: ` · ${e.at ? new Date(e.at).toLocaleString() : ""}` }),
          e.reverted_at ? el("span", { class: "tag", text: "reverted" }) : null);
        const what = e.trigger === "decision"
          ? el("div", { class: "plan-change-what", text: `chosen (${e.chosen?.n}) ${e.chosen?.label}; not ${(e.rejected || []).map((o) => `(${o.n}) ${o.label}`).join("; ") || "none"}` })
          : el("div", { class: "plan-change-what" }, ...(e.corrections || []).map((c) => el("div", {}, el("code", { text: c.old }), " → ", el("code", { text: c.new }), el("span", { class: "faint", text: ` (${c.kind})` }))));
        const diffs = (e.changes || []).map((ch) => el("details", { class: "plan-change-node" },
          el("summary", {}, el("span", { class: "mono", text: ch.node_key }), el("span", { class: "faint", text: (e.revertable || []).includes(ch.node_key) ? " · revertable" : "" })),
          el("div", { class: "plan-change-diff" },
            el("pre", { class: "md-pre plan-change-before", text: ch.before || "" }),
            el("pre", { class: "md-pre plan-change-after", text: ch.after || "" }))));
        const resets = (e.guidance_resets || []).length
          ? el("div", { class: "faint", text: `walkthroughs rewritten: ${e.guidance_resets.join(", ")}` }) : null;
        const revertBtn = (!e.reverted_at && (e.revertable || []).length)
          ? el("button", { class: "btn btn-sm", text: `↩ Revert in ${e.revertable.join(", ")}`, onclick: async () => {
              try {
                const r = await api.post(`/jobs/${jobId}/reconciliation/${e.index}/revert`, {});
                toast(r.reverted?.length ? `Reverted ${r.reverted.join(", ")}.` : "Nothing left to revert.", "ok");
                await loadChanges(); load();
              } catch (err) { toast(`Could not revert: ${err.detail || err.message}`, "err"); }
            } })
          : null;
        return el("div", { class: "plan-change" }, head, what, ...diffs, resets, revertBtn);
      });
      mount(changesPanel, el("details", { class: "brief-details plan-changes-details" },
        el("summary", {}, `Plan changes (${entries.length}) — what the confirmed fixes, decisions, notes and pins changed in the steps ahead`),
        ...rows));
    } catch (e) {
      // §17.1117 (ledger U-9) — an unreadable ledger used to look like "no
      // plan changes"; say so, and offer the retry.
      mount(changesPanel, el("div", { class: "card warn-inline" },
        el("span", { text: `⚠ Could not load the plan change ledger: ${e.detail || e.message}. ` }),
        el("button", { class: "btn btn-sm", text: "Retry", onClick: () => loadChanges() })));
    }
  }
  loadChanges();
  mount(container, header, mobileNote, reorderPanel, stage, warning, coverage, changesPanel);
  mount(canvas, loading("Loading plan…"));

  const graph = createGraphCanvas(canvas);
  graph.onNodeClick((key) => requestOpen(byKey[key]));   // opens the READ view; Edit is a verb inside

  function setView(v) {
    view = v;
    const list = v === "list";
    canvas.classList.toggle("hidden", list);
    listEl.classList.toggle("hidden", !list);
    stage.classList.toggle("as-list", list);
    fitBtn.classList.toggle("hidden", list);
    for (const [k, b] of Object.entries(viewBtns)) {
      b.classList.toggle("active", k === v);
      b.setAttribute("aria-pressed", k === v ? "true" : "false");
    }
    lede.textContent = list
      ? "Every step in the order it runs. Click one to read or edit what it will do."
      : "Every box is a step, in the order the arrows give. Click one to read or edit what it will do.";
    if (list) renderList();
    else graph.fit();
  }

  const listSearch = el("input", { class: "input input-sm step-list-search", placeholder: "Find a step…", "aria-label": "Find a step",
    onInput: (e) => { listQuery = e.target.value; renderListRows(); } });
  const listChips = el("div", { class: "row row-wrap step-list-chips" });
  const listRows = el("div", { class: "step-list-rows", role: "list" });
  mount(listEl, el("div", { class: "row row-wrap step-list-bar" }, listChips, el("span", { class: "spacer" }), listSearch), listRows);

  function renderList() {
    const { counts } = stepListModel(nodes);
    mount(listChips, ...STEP_FILTERS.filter(([k]) => k === "all" || counts[k]).map(([k, label]) =>
      el("button", { class: "btn btn-sm home-chip" + (k === listFilter ? " btn-primary" : ""), text: `${label} ${counts[k]}`,
        "aria-pressed": k === listFilter ? "true" : "false",
        onClick: () => { listFilter = k; renderList(); } })));
    renderListRows();
  }
  function renderListRows() {
    const { rows } = stepListModel(nodes, { filter: listFilter, query: listQuery });
    if (!rows.length) { mount(listRows, el("div", { class: "faint step-list-empty", text: "No steps match." })); return; }
    mount(listRows, ...rows.map((r) => {
      const row = el("div", { class: "step-row" + (r.key === selectedKey ? " selected" : "") + (r.key === (parked && parked.node_key) ? " parked" : ""), role: "listitem" },
        el("span", { class: "mono step-row-key", text: r.key }),
        el("div", { class: "step-row-main" },
          el("div", { class: "step-row-title", text: r.title }),
          el("div", { class: "step-row-meta faint" },
            r.tool ? el("span", { text: r.tool }) : null,
            r.after.length ? el("span", { text: `after ${r.after.join(", ")}${r.moreAfter ? ` +${r.moreAfter}` : ""}` }) : null),
          r.reason ? el("div", { class: "step-row-reason mono", text: r.reason }) : null),
        statusBadge(r.status));
      makeClickable(row, () => requestOpen(byKey[r.key]).then(() => renderListRows()), { label: `${r.key}: ${r.title}` });
      return row;
    }));
  }

  function closeDrawer() {
    dirtyCheck = null;
    drawer.classList.add("hidden");
    selectedKey = null;
    graph.clearSelected();
    if (view === "list") renderListRows();
    if (drawerDialog) { drawerDialog.close(); drawerDialog = null; }
  }
  function armDrawer() {
    if (drawerDialog) drawerDialog.close();
    // §17.2726 — Escape inside a text area is the operator's (dismissing an autocomplete), not "close";
    // elsewhere it asks before discarding unsaved edits.
    drawerDialog = openDialog(drawer, { label: "Step editor", trap: false, onClose: () => {
      const a = typeof document !== "undefined" ? document.activeElement : null;
      if (a && a.tagName === "TEXTAREA" && drawer.contains(a)) return;
      requestClose();
    } });
  }

  // ── Load ─────────────────────────────────────────────────────────
  async function load() {
    try {
      // §17.1513 — also read the job for the awaiting_decision frame (what the engine is
      // parked on), so the graph can mark it and the drawer can show what it will do.
      const [res, job] = await Promise.all([
        api.get(`/nodes/${jobId}`),
        jobStore.get(jobId, { fresh: true }).catch(() => null),
      ]);
      if (disposed) return;
      nodes = res.nodes || [];
      byKey = Object.fromEntries(nodes.map((n) => [n.node_key, n]));
      jobStatus = res.job_status || (job && job.status) || jobStatus;
      parked = (job && job.metadata && job.metadata.awaiting_decision) || null;
      const ran = nodes.filter((n) => n.status !== "pending");
      if (ran.length) {
        warning.classList.remove("hidden");
        mount(
          warning,
          el("span", { class: "warn-icon", text: "⚠" }),
          el("span", { text: `${ran.length} node(s) have already run. Editing prompts, tools, or dependencies will reset them and everything downstream.` })
        );
      } else {
        warning.classList.add("hidden");
      }
      const covNotes = coverageNotes(job);
      if (covNotes.length) {
        coverage.classList.remove("hidden");
        mount(coverage, el("span", { class: "warn-icon", text: "⚠" }),
          el("span", {}, ...covNotes.map((t) => el("div", { text: t }))));
      } else {
        coverage.classList.add("hidden");
      }
      graph.render(nodes, { parked: parked && parked.node_key });
      if (!view) setView(defaultPlanView(nodes.length));
      else if (view === "list") renderList();
      // §17.1513 — open the drawer only on the FIRST load. A poll tick must never re-open it:
      // that would clobber a step the operator is editing. The graph recolours live; clicking a
      // node (re)reads its current status and frame.
      // §17.2031 — a stopped job opens on the failed step that holds it: the why is the first thing on the page
      if (firstLoad && !selectedKey) selectedKey = stoppedOnKey(nodes, jobStatus);
      if (firstLoad && selectedKey && byKey[selectedKey]) {
        graph.setSelected(selectedKey);
        openEditDrawer(byKey[selectedKey]);
      }
      firstLoad = false;
      armPoll();
    } catch (e) {
      if (!disposed) mount(canvas, errorPanel(e, () => load()));
    }
  }

  // §17.1513 — while the job is still being worked, re-poll so the graph recolours as nodes
  // move pending → running → done/failed and the parked node tracks the engine. Stops itself
  // once the job is no longer live; paused while the tab is hidden (like the hub header poll).
  function armPoll() {
    if (pollTimer || disposed) return;
    if (!LIVE_STATUSES.has(String(jobStatus || ""))) return;
    pollTimer = setInterval(() => {
      if (disposed || document.hidden) return;
      if (!LIVE_STATUSES.has(String(jobStatus || ""))) { clearInterval(pollTimer); pollTimer = null; return; }
      load();
    }, 4000);   // registered in tests/test_spa_poll_modal_wiring.py
  }

  // ── The step editor: read first, edit second ─────────────────────────
  // UX overhaul phase 5. The drawer opened straight onto raw fields ("Prompt
  // template", a free-text "Tool", a free-text "Assigned model", "Tool config
  // (JSON)") and inserting a step asked the operator to INVENT a node key. Now a
  // step opens as something to read — what it does, the instructions, what it
  // uses, what it comes after — with "Edit this step" and "Insert a step after
  // this" as the two verbs; the form names things in plain words, the tool is a
  // labelled choice, the model comes from the catalog, keys are generated.
  let catalog = null;   // model ids from /models/available (fail-soft: free text still works)
  async function modelCatalog() {
    if (catalog) return catalog;
    try {
      const res = await api.get("/models/available");
      catalog = res.reachable === false ? [] : (res.models || [...(res.local || []), ...(res.cloud || [])]);
    } catch (e) { console.debug("plan: model catalog unavailable — the model field stays free text", e); catalog = []; }
    return catalog;
  }
  const titleOf = (k) => (byKey[k] && byKey[k].title) || "";

  function depsPicker(current, excludeKey) {
    const chosen = new Set(current || []);
    const list = el("div", { class: "deps-picker" },
      ...nodes.filter((n) => n.node_key !== excludeKey).map((n) => {
        const cb = el("input", { type: "checkbox", value: n.node_key, "aria-label": `${n.node_key} ${n.title || ""}`.trim() });
        if (chosen.has(n.node_key)) cb.checked = true;
        return el("label", { class: "deps-item" }, cb, el("span", { class: "mono faint deps-key", text: n.node_key }), el("span", { class: "deps-title", text: n.title || "" }));
      }));
    return { node: list, read: () => Array.from(list.querySelectorAll("input:checked")).map((i) => i.value) };
  }

  function toolSelect(current) {
    const sel = el("select", { class: "input", "aria-label": "It uses" });
    for (const [k, label] of Object.entries(TOOL_LABELS)) sel.append(el("option", { value: k, text: label, selected: k === (current || "LLM") ? "" : null }));
    if (current && !TOOL_LABELS[current]) sel.append(el("option", { value: current, text: current, selected: "" }));
    return sel;
  }

  function modelField(current) {
    const listId = `plan-models-${jobId.slice(0, 8)}`;
    const datalist = el("datalist", { id: listId });
    modelCatalog().then((list) => mount(datalist, ...list.map((m) => el("option", { value: m }))));
    const input = el("input", { class: "input", value: current || "", placeholder: "the role's default model", "aria-label": "Model for this step", list: listId });
    return { node: el("div", {}, input, datalist), read: () => input.value.trim() };
  }

  // §17.1514 — decide right on the node: POST /jobs/{id}/decide, then re-poll so the
  // node flips and the parked marker moves. Mirrors the run stage's decide verbs
  // (run / myself / skip / redraft for a hands-on step; the options for a decision node).
  // §17.2720 (review-1212 clients3-1) — the answer names the frame the drawer SHOWS (frame.frame_id):
  // a redraft parked since the drawer opened answers 409/428, and the drawer re-reads and shows it.
  async function sendDecide(frame, choice, label, { note, inputs, btns } = {}) {
    const nodeKey = frame.node_key;
    (btns || []).forEach((b) => { if (b) b.disabled = true; });
    try {
      const res = await postDecide(jobId, frame, { choice, note, inputs });
      const why = String(res.reason || "").split("\n").find((l) => l.trim()) || "";
      toast(res.outcome === "ran" ? `${nodeKey} ran — continuing.`
          : res.outcome === "already_met" ? `${nodeKey} was already done — its own checks, read after your approval, show it met; nothing ran.`
          : res.outcome === "failed" ? `${nodeKey} stopped${why ? ": " + why.slice(0, 140) : " — see the node output."}`
          : res.outcome === "redraft" ? `${nodeKey} sent back with your correction.`
          : res.outcome === "runbook" ? `${nodeKey} kept as a runbook for you.`
          : `${nodeKey} ${res.node_status || label} — continuing.`,
        res.outcome === "failed" ? "warn" : "ok");
      closeDrawer();
      await load();
    } catch (e) {
      if (frameMoved(e)) {
        toast(FRAME_MOVED_MSG, "warn");
        await load();
        if (!disposed && byKey[nodeKey]) openEditDrawer(byKey[nodeKey]);
        return;
      }
      // §17.2185 — e.detail is the readable string; e.data the structured detail.
      const dt = (e && e.data && typeof e.data === "object") ? e.data : {};
      const probs = Array.isArray(dt.problems) ? " — " + dt.problems.map((p) => `<${p.name}>: ${p.why}`).join("; ") : "";
      toast(`Could not record it: ${errText(e)}${probs}`, "err");
      (btns || []).forEach((b) => { if (b) b.disabled = false; });
    }
  }

  function parkedPanel(node) {
    // §17.1513/1514 — when the engine is parked on this node, show what it is about to do
    // AND let the operator decide here, without leaving the graph.
    if (!parked || parked.node_key !== node.node_key) return null;
    const frame = parked;   // §17.2720 — the frame this panel shows; a poll replaces `parked`, never this
    const cmds = (parked.commands || []).map((c) => (typeof c === "string" ? c : c.command)).filter(Boolean);
    const refused = (parked.refused || []).map((r) => (r && r.why) || "").filter(Boolean);
    const options = Array.isArray(parked.options) ? parked.options : [];
    const inputFields = Array.isArray(parked.inputs) ? parked.inputs : [];
    const isRun = String(parked.kind || "") === "run" || cmds.length > 0;

    const note = el("textarea", { class: "input decision-note", rows: "2", "aria-label": "Note to the engine (optional)",
      placeholder: isRun ? "Anything the engine should know, or what to fix for a redraft (optional)" : "Answer in your own words (optional)" });

    // §17.1187 — the <NAME> values the runbook needs: one field each, prefilled from pins.
    const fields = new Map();
    const inputRows = inputFields.map((i) => {
      const f = el("input", { class: "input decision-input", type: i.secret ? "password" : "text", placeholder: i.name, "aria-label": i.name, autocomplete: "off" });
      if (i.value) f.value = i.value;
      fields.set(i.name, f);
      return el("label", { class: "decision-input-row" }, el("span", { class: "mono decision-input-name", text: `<${i.name}>` }), f,
        i.hint ? el("span", { class: "dim faint", text: i.hint }) : null);
    });
    const collectInputs = () => { const v = {}; for (const [n, f] of fields) if (f.value.trim()) v[n] = f.value.trim(); return v; };
    const missingInputs = () => inputFields.filter((i) => !(fields.get(i.name) && fields.get(i.name).value.trim()));

    let actionRow;
    if (isRun) {
      const canRun = cmds.length > 0 && refused.length === 0;
      const runBtn = el("button", { class: "btn btn-sm btn-primary", text: `Run it${parked.runner ? " through " + parked.runner : ""}` });
      const selfBtn = el("button", { class: "btn btn-sm", text: "I'll do it myself" });
      const skipBtn = el("button", { class: "btn btn-sm btn-ghost", text: "Skip" });
      const redraftBtn = el("button", { class: "btn btn-sm btn-ghost", text: "↺ Redraft with my note", title: "Write what is wrong in the note, then press this." });
      const btns = [runBtn, selfBtn, skipBtn, redraftBtn];
      const gate = () => { runBtn.disabled = !canRun || missingInputs().length > 0; };
      inputFields.length && fields.forEach((f) => f.addEventListener("input", gate));
      gate();
      runBtn.onclick = () => { if (missingInputs().length) { toast(`Fill ${missingInputs().map((i) => "<" + i.name + ">").join(", ")} first.`, "warn"); return; } sendDecide(frame, "run", "ran", { note: note.value, inputs: collectInputs(), btns }); };
      selfBtn.onclick = () => sendDecide(frame, "myself", "kept as a runbook", { note: note.value, btns });
      skipBtn.onclick = () => sendDecide(frame, "skip", "skipped", { note: note.value, btns });
      redraftBtn.onclick = () => { if (!note.value.trim()) { toast("Write what is wrong in the note first.", "warn"); note.focus(); return; } sendDecide(frame, "redraft", "redrafting", { note: note.value, btns }); };
      actionRow = el("div", { class: "row row-wrap decision-actions" }, runBtn, selfBtn, skipBtn, redraftBtn);
    } else {
      // A decision node: each option is a choice; a free-text answer is also allowed.
      // §17.2721 (review-1212 clients3-2) — not on an operator step ('yours'): the server accepts only its
      // options (done/skip, operator_steps.resolve_operator); a typed answer there always 422'd bad_choice.
      const answerBtn = freeTextAllowed(frame) ? el("button", { class: "btn btn-sm", text: "Answer in my own words" }) : null;
      if (answerBtn) answerBtn.onclick = () => { if (!note.value.trim()) { toast("Type your answer in the box first.", "warn"); note.focus(); return; } sendDecide(frame, note.value.trim(), "decided", { btns: [answerBtn] }); };
      const optBtns = options.map((o) => {
        const label = (o && (o.label || o.id)) || "";
        const b = el("button", { class: "btn btn-sm btn-primary", text: label, title: (o && o.tradeoff) || "" });
        b.onclick = () => sendDecide(frame, (o && o.id) || label, "decided", { note: note.value, btns: [b] });
        return b;
      });
      actionRow = el("div", { class: "row row-wrap decision-actions" }, ...optBtns, answerBtn);
    }

    return el("div", { class: "card card-pad step-parked" },
      el("div", { class: "row" }, el("span", { class: "tag warn", text: "⏸ the engine is waiting here" }),
        parked.kind ? el("span", { class: "tag mono", text: String(parked.kind) }) : null),
      el("p", { class: "step-parked-q", text: parked.question || parked.title || "Awaiting your decision." }),
      parked.suggested ? el("p", { class: "dim", text: `Engine suggests: ${parked.suggested}` }) : null,
      // §17.2721 — an operator step says what to do (theater.showOperatorStep shows the same walkthrough)
      parkedWalkthrough(frame) ? el("div", { class: "md decision-walkthrough", html: mdToHtml(parkedWalkthrough(frame)) }) : null,
      cmds.length
        ? el("details", { class: "brief-details" }, el("summary", {}, `${cmds.length} command(s) it will run`), el("pre", { class: "md-pre", text: cmds.join("\n") }))
        : null,
      refused.length
        ? el("details", { class: "brief-details" }, el("summary", {}, `${refused.length} thing(s) it refused to run`), el("pre", { class: "md-pre", text: refused.join("\n\n") }))
        : null,
      inputRows.length ? el("div", { class: "decision-inputs" }, ...inputRows) : null,
      note,
      actionRow);
  }

  // §17.2031 — a failed step's panel: why, what it holds, and the verbs (the Run stage's showFailure, on the node).
  function failedPanel(node) {
    const m = failedStepModel(node, jobStatus, nodes);
    if (!m) return null;
    const btns = [];
    const act = async (v) => {
      if (v.key === "edit") { openEditDrawer(node, { edit: true }); return; }
      if (v.confirm && !await askConfirm(v.confirm, { title: "Skip this step?", confirmText: v.label })) return;
      btns.forEach((b) => { b.disabled = true; });
      try {
        await api.post(v.endpoint, { job_id: jobId, ...v.body });
        if (v.key === "retry") {
          // the theater starts the run when it opens (§17.818's one-shot hand-off)
          handOffAutorun(jobId);   // §17.2186 — a blocked store never fakes a failed retry
          toast(`${node.node_key} reset to pending — running it again.`, "ok");
          location.hash = `#/job/${jobId}/run`;
          return;
        }
        toast(`${node.node_key} skipped.`, "ok");
        closeDrawer();
        await load();
      } catch (e) {
        toast(`Could not ${v.key} ${node.node_key}: ${(e && e.detail) || (e && e.message)}`, "err");
        btns.forEach((b) => { b.disabled = false; });
      }
    };
    for (const v of m.verbs)
      btns.push(el("button", { class: "btn btn-sm" + (v.key === "retry" ? " btn-primary" : v.key === "skip" ? " btn-ghost" : ""),
        text: v.label, onClick: () => act(v) }));
    return el("div", { class: "card card-pad summary-card summary-failed" },
      el("div", { class: "summary-title", text: m.headline }),
      el("div", { class: "node-reason" },
        el("div", { class: "node-reason-label", text: "Why it failed" }),
        el("div", { class: "node-reason-text", text: m.reason })),
      m.holds.length ? el("p", { class: "sub", text: `Waiting on it: ${m.holds.slice(0, 8).join(", ")}${m.holds.length > 8 ? " …" : ""}` }) : null,
      el("div", { class: "row row-wrap summary-actions" }, ...btns));
  }

  function readView(node) {
    const deps = node.depends_on || [];
    const tool = TOOL_LABELS[node.tool] || node.tool || "LLM";
    return el("div", { class: "step-read" },
      parkedPanel(node),
      failedPanel(node),
      el("div", { class: "row row-wrap step-read-tags" },
        statusBadge(node.status),
        el("span", { class: "tag", text: tool }),
        node.is_deliverable ? el("span", { class: "tag deliverable", text: "★ part of the deliverable" }) : null,
        node.assigned_model ? el("span", { class: "tag mono", title: "Model for this step", text: String(node.assigned_model) }) : null),
      node.description ? el("div", { class: "md step-read-desc", html: mdToHtml(node.description) }) : el("p", { class: "dim", text: "No description." }),
      deps.length
        ? el("div", { class: "step-read-after" }, el("span", { class: "dim", text: "Comes after: " }),
            ...deps.map((k) => el("button", { class: "btn btn-sm btn-ghost step-dep", text: `${k} · ${titleOf(k).slice(0, 40)}`, title: titleOf(k), onClick: () => requestOpen(byKey[k]) })))
        : el("div", { class: "step-read-after dim", text: "A first step — nothing comes before it." }),
      node.prompt_template
        ? el("details", { class: "brief-details step-read-instructions" },
            el("summary", {}, "Instructions the engine follows for this step"),
            el("div", { class: "md", html: mdToHtml(node.prompt_template) }))
        : null,
      node.tool === "MCP" && node.tool_config
        ? el("details", { class: "brief-details" }, el("summary", {}, "Tool settings"), el("pre", { class: "md-pre json-pre", text: JSON.stringify(node.tool_config, null, 2) }))
        : null);
  }

  function openEditDrawer(node, { edit = false } = {}) {
    if (!node) return;
    dirtyCheck = null;   // the form below replaces whatever was open (callers asked via leaveDrawer)
    selectedKey = node.node_key;
    graph.setSelected(node.node_key);
    drawer.classList.remove("hidden");
    queueMicrotask(armDrawer);   // §17.1118 — after this function mounts the fields

    const head = el("div", { class: "drawer-head" },
      el("div", { class: "row" }, el("span", { class: "mono faint", text: node.node_key }), el("span", { class: "tag", title: "Edit version", text: `v${node.edit_version}` })),
      el("button", { class: "btn btn-sm btn-ghost drawer-close", text: "✕", "aria-label": "Close editor", onClick: () => requestClose() }));
    const title = el("h3", { class: "drawer-title", text: node.title || "(untitled step)" });

    if (!edit) {
      const more = el("details", { class: "verbs-more step-more" },
        el("summary", { class: "btn btn-sm btn-ghost", text: "⋯", "aria-label": "More step actions", title: "Reset or delete this step" }),
        el("div", { class: "verbs-more-body" },
          el("button", { class: "btn btn-sm btn-ghost", text: "↺ Reset to not started", onClick: () => resetNode(node.node_key) }),
          el("button", { class: "btn btn-sm btn-ghost btn-quiet-danger", text: "🗑 Delete this step", onClick: () => deleteNode(node.node_key) })));
      mount(drawer, head, title, el("div", { class: "drawer-body" }, readView(node)),
        el("div", { class: "drawer-actions" },
          el("button", { class: "btn btn-sm btn-primary", text: "✎ Edit this step", onClick: () => openEditDrawer(node, { edit: true }) }),
          el("button", { class: "btn btn-sm", text: "＋ Insert a step after this", onClick: () => openInsertDrawer({ after: node.node_key }) }),
          el("span", { class: "spacer" }), more));
      return;
    }

    const titleIn = el("input", { class: "input", value: node.title || "" });
    const descIn = el("textarea", { class: "input node-textarea", rows: 3 }, node.description || "");
    const promptIn = el("textarea", { class: "input node-textarea", rows: 8 }, node.prompt_template || "");
    const toolIn = toolSelect(node.tool);
    const model = modelField(node.assigned_model);
    const delivIn = el("input", { type: "checkbox", "aria-label": "This step produces a deliverable" });
    if (node.is_deliverable) delivIn.checked = true;
    const deps = depsPicker(node.depends_on, node.node_key);
    const cfgIn = el("textarea", { class: "input node-textarea mono", rows: 3 }, node.tool_config ? JSON.stringify(node.tool_config, null, 2) : "");
    const cfgField = field("Tool settings (JSON)", cfgIn, "Only for an MCP tool. Leave blank for none.");
    const syncCfg = () => { cfgField.hidden = toolIn.value !== "MCP"; };
    toolIn.addEventListener("change", syncCfg); syncCfg();

    const saveBtn = el("button", { class: "btn btn-sm btn-primary", text: "Save", onClick: () => save() });
    const cancelBtn = el("button", { class: "btn btn-sm btn-ghost", text: "Cancel", onClick: () => openEditDrawer(byKey[node.node_key] || node) });
    const ran = node.status !== "pending";

    mount(drawer, head, title,
      ran ? el("div", { class: "plan-warning drawer-warning" }, el("span", { class: "warn-icon", text: "⚠" }), el("span", { text: "This step has already run. Changing what it does or what it comes after resets it, and every step after it, to not started." })) : null,
      el("div", { class: "node-form" },
        field("Title", titleIn),
        field("What this step does", descIn, "One or two sentences, in plain words."),
        field("Instructions the engine follows", promptIn, "What the engine is told when it works this step, or what it walks you through."),
        field("It uses", toolIn),
        field("Model for this step", model.node, "Blank = the role's default. Pick from the catalog or type a model id."),
        field("Comes after", deps.node, "The steps that must finish before this one can start."),
        el("div", { class: "node-field row" }, delivIn, el("label", { class: "node-field-label inline", text: "Its result is part of the deliverable" })),
        cfgField),
      el("div", { class: "drawer-actions" }, saveBtn, cancelBtn));
    const editControls = [titleIn, descIn, promptIn, toolIn, delivIn, cfgIn, ...model.node.querySelectorAll("input"), ...deps.node.querySelectorAll("input")];
    const opened = formSnapshot(editControls);
    dirtyCheck = () => formSnapshot(editControls) !== opened;

    async function save() {
      const fields = {};
      if (titleIn.value !== (node.title || "")) fields.title = titleIn.value;
      if (descIn.value !== (node.description || "")) fields.description = descIn.value;
      if (promptIn.value !== (node.prompt_template || "")) fields.prompt_template = promptIn.value;
      if (toolIn.value !== (node.tool || "LLM")) fields.tool = toolIn.value;
      if (model.read() !== (node.assigned_model || "")) fields.assigned_model = model.read() || null;
      if (delivIn.checked !== !!node.is_deliverable) fields.is_deliverable = delivIn.checked;
      const newDeps = deps.read();
      if (JSON.stringify([...newDeps].sort()) !== JSON.stringify([...(node.depends_on || [])].sort())) fields.depends_on = newDeps;
      const cfgRaw = cfgIn.value.trim();
      const origCfg = node.tool_config ? JSON.stringify(node.tool_config, null, 2) : "";
      if (cfgIn.value !== origCfg) {
        if (!cfgRaw) fields.tool_config = null;
        else {
          try { fields.tool_config = JSON.parse(cfgRaw); }
          catch { toast("Tool settings are not valid JSON.", "err"); return; }
        }
      }
      if (!Object.keys(fields).length) { toast("No changes.", ""); openEditDrawer(node); return; }
      saveBtn.disabled = true;
      try {
        const res = await api.patch(`/nodes/${jobId}/${node.node_key}`, { ...fields, expected_version: node.edit_version });
        if (disposed) return;
        dirtyCheck = null;   // §17.2726 — saved: nothing left to lose
        const n = res.reset && res.reset.length;
        toast(`Saved ${node.node_key}${n ? ` — ${n} step${n === 1 ? "" : "s"} reset to not started` : ""}.`, "ok");
        await load();
      } catch (e) {
        if (disposed) return;
        if (e.status === 409) {
          toast("This step was changed elsewhere — showing the fresh version.", "err");
          await reloadAndReopen(node.node_key);
        } else {
          toast(`Save failed: ${e.detail || e.message}`, "err");
          saveBtn.disabled = false;
        }
      }
    }
  }

  async function reloadAndReopen(key) {
    try {
      const res = await api.get(`/nodes/${jobId}`);
      if (disposed) return;
      nodes = res.nodes || [];
      byKey = Object.fromEntries(nodes.map((n) => [n.node_key, n]));
      graph.render(nodes);
      if (byKey[key]) openEditDrawer(byKey[key]);
      else closeDrawer();
    } catch (e) {
      if (!disposed) toast(`Reload failed: ${e.detail || e.message}`, "err");
    }
  }

  async function resetNode(key) {
    if (!await askConfirm("Every step after it is reset too, and what they produced is cleared.",
      { title: `Reset ${key} to not started?`, confirmText: "Reset it", danger: true })) return;
    try {
      await api.post(`/nodes/${jobId}/${key}/reset`, {});
      if (disposed) return;
      toast(`${key} is back to not started.`, "ok");
      await load();
    } catch (e) {
      if (!disposed) toast(`Reset failed: ${e.detail || e.message}`, "err");
    }
  }

  async function deleteNode(key) {
    if (!await askConfirm("The steps that came after it are re-wired around it and reset to not started.",
      { title: `Delete ${key}?`, confirmText: "Delete it", danger: true })) return;
    try {
      const res = await api.del(`/nodes/${jobId}/${key}`);
      if (disposed) return;
      const extra = res.rewired && res.rewired.length ? ` — re-wired ${res.rewired.length}` : "";
      toast(`Deleted ${key}${extra}.`, "ok");
      closeDrawer();
      await load();
    } catch (e) {
      if (!disposed) toast(`Delete failed: ${e.detail || e.message}`, "err");
    }
  }

  // ── Insert ─────────────────────────────────────────────────────────
  function openInsertDrawer({ after = null } = {}) {
    dirtyCheck = null;
    selectedKey = null;
    graph.clearSelected();
    drawer.classList.remove("hidden");
    queueMicrotask(armDrawer);   // §17.1118 — after this function mounts the fields

    const key = nextNodeKey(nodes.map((n) => n.node_key));
    const titleIn = el("input", { class: "input", placeholder: "What the step achieves, e.g. Install Jellyfin" });
    const descIn = el("textarea", { class: "input node-textarea", rows: 3, placeholder: "One or two sentences, in plain words." });
    const toolIn = toolSelect(after && byKey[after] ? byKey[after].tool : "LLM");
    const promptIn = el("textarea", { class: "input node-textarea", rows: 5, placeholder: "Optional — the engine writes a walkthrough from the title and description if you leave this blank." });
    const deps = depsPicker(after ? [after] : [], null);
    const addBtn = el("button", { class: "btn btn-sm btn-primary", text: "Add the step", onClick: () => doInsert() });

    mount(drawer,
      el("div", { class: "drawer-head" },
        el("div", { class: "row" }, el("span", { class: "tag", text: "new step" }), el("span", { class: "mono faint", text: key })),
        el("button", { class: "btn btn-sm btn-ghost drawer-close", text: "✕", "aria-label": "Close editor", onClick: () => requestClose() })),
      el("h3", { class: "drawer-title", text: after ? `Insert a step after ${after}` : "Insert a step" }),
      el("div", { class: "node-form" },
        field("Title", titleIn),
        field("What this step does", descIn),
        field("It uses", toolIn),
        field("Instructions the engine follows", promptIn),
        field("Comes after", deps.node, "The steps that must finish before this one can start.")),
      el("div", { class: "drawer-actions" }, addBtn, el("button", { class: "btn btn-sm btn-ghost", text: "Cancel", onClick: () => closeDrawer() })));
    const insertControls = [titleIn, descIn, toolIn, promptIn, ...deps.node.querySelectorAll("input")];
    const opened = formSnapshot(insertControls);
    dirtyCheck = () => formSnapshot(insertControls) !== opened;
    titleIn.focus();

    async function doInsert() {
      const title = titleIn.value.trim();
      if (!title) { toast("Give the step a title.", "err"); titleIn.focus(); return; }
      addBtn.disabled = true;
      try {
        await api.post(`/nodes/${jobId}`, {
          node_key: key, title,
          description: descIn.value || null,
          tool: toolIn.value || "LLM",
          prompt_template: promptIn.value || null,
          depends_on: deps.read(),
        });
        if (disposed) return;
        toast(`Added ${key} — ${title}.`, "ok");
        closeDrawer();
        await load();
      } catch (e) {
        if (!disposed) {
          toast(`Could not add the step: ${e.detail || e.message}`, "err");
          addBtn.disabled = false;
        }
      }
    }
  }

  // ── Reorder panel ────────────────────────────────────────────────
  let reorderOpen = false;
  function toggleReorder() {
    reorderOpen = !reorderOpen;
    if (!reorderOpen) {
      reorderPanel.classList.add("hidden");
      return;
    }
    reorderPanel.classList.remove("hidden");
    let order = nodes.map((n) => n.node_key);

    function renderList() {
      mount(
        reorderPanel,
        el("div", { class: "reorder-head" }, el("strong", { text: "Execution order" }), el("button", { class: "btn btn-sm btn-primary", text: "Save order", onClick: () => saveOrder() }), el("button", { class: "btn btn-sm btn-ghost", text: "Close", onClick: () => toggleReorder() })),
        el(
          "ol",
          { class: "reorder-list" },
          ...order.map((k, i) =>
            el(
              "li",
              { class: "reorder-item" },
              el("span", { class: "mono", text: k }),
              el("span", { class: "faint", text: byKey[k] ? byKey[k].title || "" : "" }),
              el("span", { class: "spacer" }),
              // §17.2716 (review-1212 clients-14) — an icon-only button names the step it moves
              el("button", { class: "btn btn-xs", text: "↑", "aria-label": moveLabel(k, byKey[k] && byKey[k].title, "up"), title: "Move up", disabled: i === 0, onClick: () => move(i, -1) }),
              el("button", { class: "btn btn-xs", text: "↓", "aria-label": moveLabel(k, byKey[k] && byKey[k].title, "down"), title: "Move down", disabled: i === order.length - 1, onClick: () => move(i, 1) })
            )
          )
        )
      );
    }
    function move(i, d) {
      if (moveItem(order, i, d)) renderList();
    }
    async function saveOrder() {
      try {
        await api.post(`/nodes/${jobId}/reorder`, { ordered_keys: order });
        if (disposed) return;
        toast("Order saved.", "ok");
        toggleReorder();
        await load();
      } catch (e) {
        if (!disposed) toast(`Reorder failed: ${e.detail || e.message}`, "err");
      }
    }
    renderList();
  }

  load();

  return () => {
    disposed = true;
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    document.removeEventListener("click", onDocClick);
    graph.destroy();
  };
}
