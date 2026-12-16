// §17.3056 — Templates (a Knowledge tab): finished runs saved as reusable, versioned plans. The list is yours and the
// shared ones; a template shows its versions, the chosen version's parameters as a "Run with parameters" form (a new
// job at the approval gate), its steps, a structural diff between two versions, and each version's run history.
import * as api from "../api.js";
import { el, mount, timeAgo, fmtDate, fmtUsd, errText } from "../util.js";
import { emptyState, errorPanel, loading, toast, askConfirm } from "../components.js";

/** The values a Run form sends: only the non-secret parameters, trimmed, and only those the caller changed from the
 * default (a parameter left at its default is not sent — the server applies the default). */
export function runParams(params, values) {
  const out = {};
  for (const p of params || []) {
    if (p.secret) continue;
    const v = String((values || {})[p.name] ?? "").trim();
    if (v && v !== String(p.default ?? "")) out[p.name] = v;
  }
  return out;
}

/** Non-secret parameters still missing a value (required with no default and nothing typed). */
export function missingParams(params, values) {
  return (params || []).filter((p) => !p.secret && !String((values || {})[p.name] ?? "").trim()
    && (p.default == null || p.default === "")).map((p) => p.name);
}

/** "2 of 3 (67%)" / "no finished runs". */
export function successText(s) {
  if (!s || s.success_rate == null) return "no finished runs";
  const done = (s.completed || 0) + (s.failed || 0) + (s.cancelled || 0);
  return `${s.completed || 0} of ${done} (${Math.round(100 * s.success_rate)}%)`;
}

/** One line per diff section, in reading order; [] when the versions are the same. */
export function diffLines(d) {
  if (!d) return [];
  const out = [];
  const list = (label, xs) => { if (xs && xs.length) out.push(`${label}: ${xs.join(", ")}`); };
  list("Steps added", d.nodes_added);
  list("Steps removed", d.nodes_removed);
  for (const c of d.nodes_changed || []) out.push(`Step ${c.node_key} changed: ${c.fields.join(", ")}`);
  for (const [a, b] of d.edges_added || []) out.push(`+ ${a} → ${b}`);
  for (const [a, b] of d.edges_removed || []) out.push(`− ${a} → ${b}`);
  list("Parameters added", d.parameters_added);
  list("Parameters removed", d.parameters_removed);
  list("Parameters changed", d.parameters_changed);
  if (d.brief_diff) out.push("The brief changed");
  if (d.input_text_diff) out.push("The request text changed");
  return out;
}

function header(title, sub) {
  return el("div", { class: "view-header" }, el("div", {}, el("h1", { text: title }), el("div", { class: "sub", text: sub })));
}

// ── the list ───────────────────────────────────────────────────────────
function renderList(container, embedded) {
  let disposed = false;
  const box = el("div", {}, loading("Loading templates…"));
  mount(container,
    embedded
      ? el("p", { class: "dim hub-lede", text: "Finished runs kept as plans you can run again with new values. Save one from a completed job's ⋯ menu." })
      : header("Templates", "Finished runs kept as plans you can run again with new values."),
    box);
  (async () => {
    try {
      const rows = await api.get("/templates");
      if (disposed) return;
      if (!rows.length) {
        mount(box, emptyState({ icon: "❏", title: "No templates yet",
          body: "Open a completed job, then ⋯ › Save as template. Its plan, brief and values become version 1." }));
        return;
      }
      mount(box, el("table", { class: "table" },
        el("thead", {}, el("tr", {}, ...["Template", "Version", "Owner", "Updated", ""].map((h) => el("th", { text: h })))),
        el("tbody", {}, ...rows.map((t) => el("tr", { "data-key": t.template_id },
          el("td", {}, el("a", { href: `#/templates/${t.template_id}`, text: t.name }),
            t.description ? el("div", { class: "faint", text: t.description.slice(0, 140) }) : null),
          el("td", { text: t.latest_version ? `v${t.latest_version}` : "—" }),
          el("td", {}, t.owner || "—", t.shared ? el("span", { class: "badge", text: "shared" }) : null),
          el("td", { title: fmtDate(t.updated_at), text: timeAgo(t.updated_at) }),
          el("td", {}, el("a", { class: "btn btn-sm", href: `#/templates/${t.template_id}`, text: "Open" })))))));
    } catch (e) {
      if (!disposed) mount(box, errorPanel(e, () => renderList(container, embedded)));
    }
  })();
  return () => { disposed = true; };
}

// ── one template ───────────────────────────────────────────────────────
function runForm(tid, version) {
  const params = version.parameters || [];
  const inputs = {};
  const rows = params.map((p) => {
    if (p.secret) {
      return el("div", { class: "brief-field" },
        el("div", { class: "brief-key", text: p.name }),
        el("div", { class: "brief-val faint", text: "secret — read by name from the engine's secret store at run time; never typed here" }));
    }
    const input = el("input", { class: "input input-sm", value: p.default ?? "", placeholder: p.required ? "required" : "",
      "aria-label": p.name, name: p.name });
    inputs[p.name] = input;
    return el("label", { class: "brief-field" },
      el("div", { class: "brief-key", text: `${p.name} · ${p.type}` }),
      input,
      p.source ? el("div", { class: "faint", text: p.source }) : null);
  });
  const title = el("input", { class: "input input-sm", placeholder: "job title (optional)", "aria-label": "Job title" });
  const submit = el("button", { class: "btn btn-primary btn-sm", type: "submit", text: `Run v${version.version}` });
  const form = el("form", { class: "card card-pad template-run", onsubmit: async (ev) => {
    ev.preventDefault();
    const values = Object.fromEntries(Object.entries(inputs).map(([k, n]) => [k, n.value]));
    const missing = missingParams(params, values);
    if (missing.length) { toast(`Fill in: ${missing.join(", ")}`, "err"); return; }
    submit.disabled = true;
    try {
      const body = { version: version.version, params: runParams(params, values) };
      if (title.value.trim()) body.title = title.value.trim();
      const res = await api.post(`/templates/${tid}/instantiate`, body);
      if (res.missing_secrets && res.missing_secrets.length) {
        toast(`Store these secrets before approving: ${res.missing_secrets.join(", ")}`, "warn");
      } else {
        toast("A new job is waiting at the approval gate.", "ok");
      }
      location.hash = `#/job/${res.job_id}`;
    } catch (e) {
      toast(`Could not start it: ${errText(e)}`, "err");
    } finally { submit.disabled = false; }
  } },
    el("h3", { class: "brief-heading", text: "Run with parameters" }),
    el("p", { class: "dim", text: "Starts a job with this plan and these values at the approval gate — no ideation, no planning. Approve it like any job." }),
    ...(rows.length ? rows : [el("p", { class: "faint", text: "This version has no parameters." })]),
    title, el("div", { class: "row" }, submit));
  return form;
}

function stepsCard(version) {
  return el("div", { class: "card card-pad" },
    el("h3", { class: "brief-heading", text: `Steps (${(version.nodes || []).length})` }),
    el("ol", { class: "template-steps" }, ...(version.nodes || []).map((n) => el("li", {},
      el("code", { text: n.node_key }), " ", el("span", { class: "badge", text: n.tool }), " ", n.title,
      n.depends_on && n.depends_on.length ? el("span", { class: "faint", text: `  ← ${n.depends_on.join(", ")}` }) : null))),
    el("div", { class: "faint", text: `From job ${(version.provenance || {}).source_job_id || "—"} · engine ${String((version.provenance || {}).engine_commit || "—").slice(0, 12)}` }));
}

function diffCard(tid, versions) {
  const nums = versions.map((v) => v.version).sort((a, b) => a - b);
  const pick = (dflt, label) => el("select", { class: "input input-sm", "aria-label": label },
    ...nums.map((n) => el("option", { value: String(n), text: `v${n}`, selected: n === dflt })));
  const from = pick(nums[Math.max(0, nums.length - 2)], "From version");
  const to = pick(nums[nums.length - 1], "To version");
  const out = el("div", {});
  const go = async () => {
    mount(out, loading("Comparing…"));
    try {
      const d = await api.get(`/templates/${tid}/diff`, { query: { from: from.value, to: to.value } });
      const lines = diffLines(d);
      mount(out,
        lines.length ? el("ul", {}, ...lines.map((l) => el("li", { text: l }))) : el("p", { class: "faint", text: "No differences." }),
        ...(d.nodes_changed || []).flatMap((c) => Object.entries(c.text_diffs || {}).map(([f, t]) =>
          el("details", {}, el("summary", {}, `${c.node_key} · ${f}`), el("pre", { class: "md-pre", text: t })))));
    } catch (e) { mount(out, errorPanel(e)); }
  };
  return el("div", { class: "card card-pad" },
    el("h3", { class: "brief-heading", text: "Compare versions" }),
    el("div", { class: "row" }, from, to, el("button", { class: "btn btn-sm", type: "button", text: "Compare", onClick: go })),
    out);
}

function historyCard(tid) {
  const box = el("div", {}, loading("Loading runs…"));
  (async () => {
    try {
      const h = await api.get(`/templates/${tid}/runs`);
      if (!h.runs.length) { mount(box, el("p", { class: "faint", text: "Not run yet." })); return; }
      mount(box,
        el("table", { class: "table" },
          el("thead", {}, el("tr", {}, ...["Version", "Runs", "Succeeded", "Mean time", "Cost"].map((x) => el("th", { text: x })))),
          el("tbody", {}, ...h.versions.map((s) => el("tr", {},
            el("td", { text: `v${s.version}` }), el("td", { text: String(s.runs) }), el("td", { text: successText(s) }),
            el("td", { text: s.mean_duration_s == null ? "—" : `${(s.mean_duration_s / 60).toFixed(1)} min` }),
            el("td", { text: fmtUsd(s.cost_usd) }))))),
        el("ul", { class: "template-runs" }, ...h.runs.slice(0, 20).map((r) => el("li", {},
          el("a", { href: `#/job/${r.job_id}`, text: r.title }), ` · v${r.version} · ${r.status} · ${timeAgo(r.created_at)}`))));
    } catch (e) { mount(box, errorPanel(e)); }
  })();
  return el("div", { class: "card card-pad" }, el("h3", { class: "brief-heading", text: "Run history" }), box);
}

function renderOne(container, tid, wanted) {
  let disposed = false;
  mount(container, loading("Loading the template…"));
  (async () => {
    try {
      const t = await api.get(`/templates/${tid}`);
      const vnum = wanted || t.latest_version;
      const v = await api.get(`/templates/${tid}/versions/${vnum}`);
      if (disposed) return;
      const share = t.can_edit ? el("button", { class: "btn btn-sm btn-ghost", type: "button",
        text: t.shared ? "Make private" : "Share with everyone", onClick: async () => {
          try { await api.patch(`/templates/${tid}`, { shared: !t.shared }); renderOne(container, tid, wanted); }
          catch (e) { toast(`Could not change it: ${errText(e)}`, "err"); }
        } }) : null;
      const del = t.can_edit ? el("button", { class: "btn btn-sm btn-ghost", type: "button", text: "Delete…", onClick: async () => {
        if (!(await askConfirm("Delete this template and every version? Jobs it started stay.", { confirmText: "Delete" }))) return;
        try { await api.del(`/templates/${tid}`); location.hash = "#/templates"; }
        catch (e) { toast(`Could not delete it: ${errText(e)}`, "err"); }
      } }) : null;
      mount(container,
        el("div", { class: "view-header" },
          el("div", {}, el("a", { class: "btn btn-sm btn-ghost", href: "#/templates", text: "← Templates" }),
            el("h1", { text: t.name }),
            el("div", { class: "sub", text: `${t.owner || "—"} · ${t.shared ? "shared" : "private"} · ${t.versions.length} version${t.versions.length === 1 ? "" : "s"}` })),
          el("div", { class: "header-actions" }, share, del)),
        t.description ? el("p", { class: "dim", text: t.description }) : null,
        el("div", { class: "row row-wrap template-versions" }, ...t.versions.map((s) => el("a", {
          class: "btn btn-sm" + (s.version === v.version ? " btn-primary" : " btn-ghost"),
          href: `#/templates/${tid}/${s.version}`, title: `${s.note || ""} · ${fmtDate(s.created_at)}`, text: `v${s.version}` }))),
        runForm(tid, v),
        stepsCard(v),
        t.versions.length > 1 ? diffCard(tid, t.versions) : null,
        historyCard(tid));
    } catch (e) {
      if (!disposed) mount(container, errorPanel(e, () => renderOne(container, tid, wanted)));
    }
  })();
  return () => { disposed = true; };
}

export default function templates(container, params, opts = {}) {
  const p = params || {};
  const tid = p.templateId || p.sessionId || null;
  const version = p.version ? Number(p.version) : null;
  return tid ? renderOne(container, tid, version) : renderList(container, !!(opts && opts.embedded));
}

/** Only a completed run with a plan becomes a template (the server answers anything else with a 409). */
export function templateSavable(job) {
  return !!job && job.status === "completed" && Number(job.node_count || 0) > 0;
}

/** §17.3056 — "Save as template" on a completed job: name it, and the run becomes version 1. */
export async function saveJobAsTemplate(jobId, job, askText) {
  const name = await askText("Name the template. Its plan, brief and the values it used are kept; secrets are kept by name only.",
    { title: "Save as template", placeholder: (job && job.title) || "", confirmText: "Save", allowEmpty: true });
  if (name === null) return null;
  try {
    const res = await api.post("/templates", { job_id: jobId, name: (name || "").trim() || (job && job.title) || "Untitled template" });
    toast(`Saved as a template (v${res.version}).`, "ok");
    location.hash = `#/templates/${res.template_id}`;
    return res;
  } catch (e) {
    toast(`Could not save it: ${errText(e)}`, "err");
    return null;
  }
}
