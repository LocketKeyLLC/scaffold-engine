// §17.3032 — Audit: the engine's append-only audit log (GET /audit, admin only). Every state-changing request
// and security event: who (identity, role, key / service / SSO session), from where, what (action, route,
// target), and how it ended. Filters + "Older" paging (the server's keyset cursor).
import * as api from "../api.js";
import { el, mount, timeAgo, fmtDate } from "../util.js";
import { emptyState, errorPanel, loading } from "../components.js";

export const OUTCOMES = ["", "ok", "denied", "refused", "error"];

/** The GET /audit query for the filter values (blank → not sent) and an optional cursor. */
export function auditQuery(f = {}, cursor = null, limit = 50) {
  const q = { limit };
  for (const k of ["actor", "action", "target", "outcome"]) {
    const v = String(f[k] ?? "").trim();
    if (v) q[k] = v;
  }
  if (cursor) q.cursor = cursor;
  return q;
}

/** How the caller reached the engine, in a few words. */
export function credentialOf(e) {
  if (e.session_ref) return `SSO session ${e.session_ref.slice(0, 8)}`;
  if (e.via_service) return `via ${e.via_service}`;
  if (e.key_id != null) return `key #${e.key_id}`;
  return e.actor ? "master key" : "—";
}

/** One line for an event's target: "job 1234abcd" / "secret DB_PASS". */
export function targetOf(e) {
  if (!e.target_id) return "";
  const id = /^[0-9a-f-]{36}$/i.test(e.target_id) ? e.target_id.slice(0, 8) : e.target_id;
  return `${e.target_type || "target"} ${id}`;
}

const OUTCOME_CLASS = { ok: "ok", denied: "err", refused: "warn", error: "err" };

function row(e) {
  const detail = e.detail && Object.keys(e.detail).length ? JSON.stringify(e.detail) : "";
  return el("tr", { "data-key": String(e.id) },
    el("td", { title: fmtDate(e.at), text: timeAgo(e.at) }),
    el("td", {}, el("code", { text: e.action })),
    el("td", {}, el("span", { class: `badge ${OUTCOME_CLASS[e.outcome] || ""}`, text: e.status_code ? `${e.outcome} ${e.status_code}` : e.outcome })),
    el("td", {}, e.actor || el("span", { class: "faint", text: "anonymous" }), el("div", { class: "faint", text: [e.role, credentialOf(e)].filter(Boolean).join(" · ") })),
    el("td", { text: targetOf(e) }),
    el("td", { class: "faint", text: e.source_ip || "" }),
    el("td", {}, detail ? el("code", { class: "faint", text: detail.slice(0, 200), title: detail }) : null),
  );
}

export default function audit(container, params, opts = {}) {
  const embedded = !!(opts && opts.embedded);
  let disposed = false;
  let cursor = null;
  const inputs = {
    actor: el("input", { class: "input input-sm", placeholder: "who (identity)", "aria-label": "Actor" }),
    action: el("input", { class: "input input-sm", placeholder: "action prefix (key. / sso. / http:POST /jobs)", "aria-label": "Action" }),
    target: el("input", { class: "input input-sm", placeholder: "target id", "aria-label": "Target" }),
    outcome: el("select", { class: "input input-sm", "aria-label": "Outcome" }, ...OUTCOMES.map((o) => el("option", { value: o, text: o || "any outcome" }))),
  };
  const body = el("tbody", {});
  const more = el("button", { class: "btn btn-sm", type: "button", text: "Older", hidden: true });
  const box = el("div", {});

  function values() {
    return Object.fromEntries(Object.entries(inputs).map(([k, n]) => [k, n.value]));
  }

  async function load(append = false) {
    if (!append) { cursor = null; mount(box, loading("Loading the audit log…")); }
    try {
      const res = await api.get("/audit", { query: auditQuery(values(), append ? cursor : null) });
      if (disposed) return;
      const events = res.events || [];
      cursor = res.next_cursor || null;
      more.hidden = !cursor;
      if (!append) {
        if (!events.length) {
          mount(box, emptyState({ icon: "⚖", title: "No events", body: "Nothing matches these filters." }));
          return;
        }
        body.replaceChildren();
        mount(box, el("table", { class: "table" },
          el("thead", {}, el("tr", {}, ...["When", "Action", "Outcome", "Who", "Target", "From", "Detail"].map((h) => el("th", { text: h })))),
          body), more);
      }
      body.append(...events.map(row));
    } catch (e) {
      if (!disposed) mount(box, errorPanel(e, () => load(false)));
    }
  }

  const form = el("form", { class: "row audit-filters", onsubmit: (ev) => { ev.preventDefault(); load(false); } },
    inputs.actor, inputs.action, inputs.target, inputs.outcome,
    el("button", { class: "btn btn-sm", type: "submit", text: "Filter" }));
  more.addEventListener("click", () => load(true));
  if (params && params.actor) inputs.actor.value = params.actor;

  mount(container,
    embedded
      ? el("p", { class: "dim hub-lede", text: "Every change made to the engine and every sign-in, newest first. Admins only; the log cannot be edited, and old rows leave only by the retention setting." })
      : el("div", { class: "view-header" }, el("div", {}, el("h1", { text: "Audit log" }), el("div", { class: "sub", text: "Who changed what, from where, and how it ended." }))),
    form, box);
  load(false);
  return () => { disposed = true; };
}
