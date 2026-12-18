// §17.3141 — Access (Settings, admin only): who can reach the engine and how much they may use.
//   Keys    — scoped API keys (GET/POST /admin/keys, POST /admin/keys/{id}/revoke). A new key is shown ONCE.
//   People  — single sign-on subjects and front-door (Open WebUI) users in one table: their role, the identity
//             they act as, live sessions; edit the role/identity, sign an SSO subject out everywhere.
//   Quotas  — the QUOTA_* defaults (read-only) and per-principal overrides (set / clear), with a principal's usage.
// Every call is the same module function keyctl runs (app/routers/access.py), so the console and `make key-*`
// cannot disagree; every change lands in the audit log.
import * as api from "../api.js";
import { el, mount, timeAgo, fmtDate, errWithHint } from "../util.js";
import { askConfirm, askForm, emptyState, errorPanel, loading, showSecretOnce, statTile, toast } from "../components.js";
import { hubTabs } from "./knowledge.js";
import { LABELS as QUOTA_LABELS, pressure, usageText } from "./usage.js";

export const SUBTABS = [["keys", "Keys"], ["people", "People"], ["quotas", "Quotas"]];
export const SUB_ALIASES = { key: "keys", "api-keys": "keys", users: "people", sso: "people", delegates: "people",
                             quota: "quotas", overrides: "quotas" };
export const ROLE_OPTIONS = [["user", "user — sees only its own work"], ["admin", "admin — sees and manages everything"]];

export function resolveSub(raw) {
  const s = SUB_ALIASES[raw] || raw;
  return SUBTABS.some(([k]) => k === s) ? s : SUBTABS[0][0];
}

// ── pure helpers (tested in tests/ui/access.test.mjs) ─────────────────────
/** The POST /admin/keys body from the New-key form. */
export function keyCreateBody(v) {
  const owner = String(v.owner || "").trim();
  return { label: String(v.label || "").trim(), owner: owner || null, role: v.role === "admin" ? "admin" : "user",
           service: !!v.service };
}

/** SSO subjects and front-door users as one list of people (the People table). */
export function peopleRows(ssoSubjects = [], delegates = []) {
  const sso = ssoSubjects.map((s) => ({
    kind: "sso", key: `sso:${s.issuer}|${s.subject}`, name: s.display_name || s.subject, id: s.subject,
    via: "Single sign-on", acts_as: s.acts_as, identity: s.identity || "", role: s.role, mapped: !!s.mapped,
    sessions: Number(s.live_sessions || 0), seen: s.last_login_at || s.created_at, issuer: s.issuer, subject: s.subject,
  }));
  const fd = delegates.map((d) => ({
    kind: "delegate", key: `fd:${d.service}|${d.external_id}`, name: d.external_id, id: d.external_id,
    via: `Front door (${d.service})`, acts_as: d.acts_as, identity: d.identity || "", role: d.role,
    mapped: !!d.mapped_at, sessions: null, seen: d.created_at, service: d.service, external_id: d.external_id,
  }));
  return [...sso, ...fd];
}

/** The role a person really has: an unmapped SSO subject is a user unless the OIDC_ADMIN_* allow-list raises it. */
export function roleText(p) {
  if (p.kind === "sso" && !p.mapped) return "user (not mapped)";
  return p.role;
}

/** The mapping POST for a person and the Edit form's values. */
export function mapRequest(p, v) {
  const role = v.role === "admin" ? "admin" : "user";
  const identity = String(v.identity || "").trim() || null;
  if (p.kind === "sso") return ["/admin/sso/subjects/map", { subject: p.subject, issuer: p.issuer, role, identity }];
  return ["/admin/delegates/map", { service: p.service, external_id: p.external_id, role, identity }];
}

/** §17.3186 — the quotas' everyone row: its limits are the defaults for every non-admin without their own. */
export const EVERYONE = "*";

/** What happens at a limit, in the words the person who hits it will read. */
export const QUOTA_HIT_TEXT = "When someone reaches a limit, the engine does not start the new job or research run; " +
  "they see a message saying what they used, when it resets (midnight UTC for daily limits, the 1st of the month for " +
  "monthly ones) and to ask you for more. Work already running is never stopped. Model spend counts only models with " +
  "a price set, so the job and research counts are the limits that always apply.";

/** The line under the Defaults heading: where the numbers come from and whether admins are limited. */
export function defaultsText(q) {
  const changed = Object.keys(q.everyone || {}).length > 0;
  const src = changed ? "You changed some of these for everyone (Change defaults; blank returns one to the built-in value)."
                      : "These are the engine's built-in defaults (Change defaults to set your own).";
  return `${src} 0 means no limit. ${q.admin_exempt ? "Admins are never limited unless you give one their own limits below." : "Admins are limited too."}`;
}

export const QUOTA_NAMES = ["concurrent_jobs", "jobs_per_day", "llm_usd_per_day", "llm_usd_per_month", "research_per_day"];

/** A limit value as words: 0 = no limit; money as dollars. */
export function limitText(name, v) {
  if (v == null) return "default";
  if (Number(v) <= 0) return "no limit";
  return name.startsWith("llm_usd") ? `$${Number(v).toFixed(2)}` : String(Math.round(Number(v)));
}

/** The POST /admin/quotas/set ``limits`` from the override form: a number sets it, a blank drops an existing
 *  override (null) and is skipped otherwise. Returns {limits} or {error}. */
export function quotaLimits(values, existing = {}) {
  const limits = {};
  for (const name of QUOTA_NAMES) {
    const raw = String(values[name] ?? "").trim();
    if (raw === "") {
      if (existing[name] != null) limits[name] = null;
      continue;
    }
    const n = Number(raw);
    if (!Number.isFinite(n) || n < 0) return { error: `${QUOTA_LABELS[name] || name}: a number of 0 or more (0 = no limit), or blank for the default.` };
    limits[name] = n;
  }
  if (!Object.keys(limits).length) return { error: "Nothing to set: give at least one limit." };
  return { limits };
}

// ── view ──────────────────────────────────────────────────────────────────
export default function access(container, params, opts = {}) {
  const sub = resolveSub(params && (params.sub || params.access));
  let disposed = false;
  const panel = el("div", { class: "access-panel" }, loading("Loading…"));
  mount(container,
    el("p", { class: "dim hub-lede", text: "Who can reach this engine and how much they may use. Admins only; every change is in the audit log (Settings › Audit)." }),
    hubTabs(SUBTABS, sub, (k) => `#/settings/access/${k}`),
    panel);
  const alive = () => !disposed;
  const RENDER = { keys: renderKeys, people: renderPeople, quotas: renderQuotas };
  RENDER[sub](panel, alive);
  return () => { disposed = true; };
}

function fail(what, e) {
  toast(`${what}: ${errWithHint(e)}`, "err");
}

// ── Keys ──────────────────────────────────────────────────────────────────
function renderKeys(box, alive) {
  let showRevoked = false;
  const list = el("div", {});
  const revokedBox = el("input", { type: "checkbox", id: "access-keys-revoked" });
  revokedBox.addEventListener("change", () => { showRevoked = !!revokedBox.checked; load(); });
  const newBtn = el("button", { class: "btn btn-sm btn-primary", type: "button", text: "New key", onClick: () => mint() });
  mount(box,
    el("div", { class: "row access-toolbar" }, newBtn, el("span", { class: "spacer" }),
      el("label", { class: "row", for: "access-keys-revoked" }, revokedBox, el("span", { text: "Show revoked keys" }))),
    list);

  async function load() {
    mount(list, loading("Loading keys…"));
    try {
      const keys = await api.get("/admin/keys", { query: showRevoked ? { include_revoked: "true" } : null });
      if (!alive()) return;
      if (!keys.length) {
        mount(list, emptyState({ icon: "🔑", title: "No scoped keys", body: "Only the master key reaches this engine. Make a key per person or device with New key." }));
        return;
      }
      mount(list, el("table", { class: "table access-keys" },
        el("thead", {}, el("tr", {}, ...["#", "Label", "Owner", "Role", "Kind", "Created", "Status", ""].map((h) => el("th", { text: h })))),
        el("tbody", {}, ...keys.map(keyRow))));
    } catch (e) {
      if (alive()) mount(list, errorPanel(e, load));
    }
  }

  function keyRow(k) {
    const live = !k.revoked_at;
    return el("tr", { "data-key": `key-${k.id}` },
      el("td", { class: "mono", text: String(k.id) }),
      el("td", { text: k.label }),
      el("td", { text: k.owner || "" }, k.owner ? null : el("span", { class: "faint", text: `key:${k.id}` })),
      el("td", {}, el("span", { class: `badge plain${k.role === "admin" ? " st-blocked" : ""}`, text: k.role })),
      el("td", { text: k.acts_for_users ? "service (acts for its front door's users)" : "personal" }),
      el("td", { title: fmtDate(k.created_at), text: timeAgo(k.created_at) }),
      el("td", {}, live ? el("span", { class: "badge st-completed", text: "live" })
                        : el("span", { class: "badge st-cancelled", text: "revoked", title: fmtDate(k.revoked_at) })),
      el("td", {}, live ? el("button", { class: "btn btn-sm btn-danger", type: "button", text: "Revoke",
                                         "aria-label": `Revoke key #${k.id} (${k.label})`, onClick: () => revoke(k) }) : null));
  }

  async function mint() {
    const v = await askForm("New API key", [
      { name: "label", label: "Label", required: true, placeholder: "alice laptop", hint: "Who or what holds it — shown in this list and the audit log." },
      { name: "owner", label: "Owner (identity)", placeholder: "alice", hint: "Keys with the same owner are one user and share their jobs. Blank: the key is its own user (key:<id>)." },
      { name: "role", label: "Role", type: "select", options: ROLE_OPTIONS, value: "user" },
      { name: "service", label: "Service key (a front door such as the Open WebUI pipelines acting for each of its users)", type: "checkbox" },
    ], { confirmText: "Create key" });
    if (!v || !alive()) return;
    let minted;
    try {
      minted = await api.post("/admin/keys", keyCreateBody(v));
    } catch (e) {
      fail("Could not create the key", e);
      return;
    }
    const raw = minted.raw_key;
    minted.raw_key = undefined;   // the dialog holds the only copy from here
    await showSecretOnce(raw, {
      title: `Key #${minted.id} created`, label: "New key",
      message: minted.acts_for_users
        ? `Put it in the front door's API key setting. Its users act as "${minted.owner || `key:${minted.id}`}/<user id>" (role user) until you map them under People.`
        : `Give it to ${minted.owner || minted.label}: it is their X-API-Key value.`,
    });
    if (alive()) load();
  }

  async function revoke(k) {
    const yes = await askConfirm(`Key #${k.id} "${k.label}" stops working at once: its next request is refused. This cannot be undone (make a new key instead).`,
      { title: "Revoke this key?", confirmText: "Revoke", danger: true });
    if (!yes || !alive()) return;
    try {
      await api.post(`/admin/keys/${k.id}/revoke`, {});
      toast(`Key #${k.id} revoked.`, "ok");
    } catch (e) {
      fail("Could not revoke the key", e);
    }
    if (alive()) load();
  }

  load();
}

// ── People ────────────────────────────────────────────────────────────────
function renderPeople(box, alive) {
  async function load() {
    mount(box, loading("Loading people…"));
    try {
      const [sso, delegates] = await Promise.all([api.get("/admin/sso/subjects"), api.get("/admin/delegates")]);
      if (!alive()) return;
      const rows = peopleRows(sso.subjects || [], delegates || []);
      const note = el("p", { class: "dim small", text: sso.enabled
        ? "Single sign-on is on: a first sign-in is a user until you give it a role here."
        : "Single sign-on is off (OIDC_ENABLED); subjects that signed in before are still listed. Front-door users appear on their first request through a service key." });
      if (!rows.length) {
        mount(box, note, emptyState({ icon: "👤", title: "Nobody yet", body: "People appear here after their first single sign-on, or their first request through a service key (Keys › New key › Service key)." }));
        return;
      }
      mount(box, note, el("table", { class: "table access-people" },
        el("thead", {}, el("tr", {}, ...["Name", "Signs in through", "Acts as", "Role", "Sessions", "Last seen", ""].map((h) => el("th", { text: h })))),
        el("tbody", {}, ...rows.map(personRow))));
    } catch (e) {
      if (alive()) mount(box, errorPanel(e, load));
    }
  }

  function personRow(p) {
    return el("tr", { "data-key": p.key },
      el("td", {}, el("div", { text: p.name }), p.name !== p.id ? el("div", { class: "faint mono", text: p.id }) : null),
      el("td", { text: p.via }),
      el("td", { class: "mono", text: p.acts_as }),
      el("td", {}, el("span", { class: `badge plain${p.role === "admin" && p.mapped ? " st-blocked" : ""}`, text: roleText(p) })),
      el("td", { text: p.sessions == null ? "—" : String(p.sessions) }),
      el("td", { title: fmtDate(p.seen), text: p.seen ? timeAgo(p.seen) : "" }),
      el("td", { class: "row" },
        el("button", { class: "btn btn-sm", type: "button", text: "Edit", "aria-label": `Edit the role of ${p.name}`, onClick: () => edit(p) }),
        p.kind === "sso" ? el("button", { class: "btn btn-sm btn-danger", type: "button", text: "Sign out everywhere",
          "aria-label": `Sign ${p.name} out of every session`, disabled: !p.sessions, onClick: () => signOut(p) }) : null));
  }

  async function edit(p) {
    const v = await askForm(`Role for ${p.name}`, [
      { name: "role", label: "Role", type: "select", options: ROLE_OPTIONS, value: p.mapped ? p.role : "user" },
      { name: "identity", label: "Acts as (identity)", value: p.identity, placeholder: p.acts_as,
        hint: "The identity their jobs and usage are recorded under. Blank: the derived one. Give the same identity as a key's owner to make them one user." },
    ], { message: p.kind === "sso" ? "Applies to their live sessions at once." : "Applies to their next request through the front door.",
         confirmText: "Save" });
    if (!v || !alive()) return;
    const [path, body] = mapRequest(p, v);
    try {
      await api.post(path, body);
      toast(`${p.name} is now ${body.role}.`, "ok");
    } catch (e) {
      fail("Could not change the role", e);
    }
    if (alive()) load();
  }

  async function signOut(p) {
    const yes = await askConfirm(`End all ${p.sessions} live session(s) of ${p.name}? They must sign in again.`,
      { title: "Sign out everywhere?", confirmText: "Sign out", danger: true });
    if (!yes || !alive()) return;
    try {
      const r = await api.post("/admin/sso/subjects/revoke", { subject: p.subject, issuer: p.issuer });
      toast(`${r.revoked} session(s) ended.`, "ok");
    } catch (e) {
      fail("Could not sign them out", e);
    }
    if (alive()) load();
  }

  load();
}

// ── Quotas ────────────────────────────────────────────────────────────────
function renderQuotas(box, alive) {
  const usageBox = el("div", { class: "access-usage", "aria-live": "polite" });

  async function load() {
    mount(box, loading("Loading quotas…"));
    try {
      const q = await api.get("/admin/quotas");
      if (!alive()) return;
      const defaults = el("div", { class: "grid grid-3" },
        ...QUOTA_NAMES.map((n) => statTile(QUOTA_LABELS[n] || n, limitText(n, q.defaults[n]), {
          title: (q.everyone || {})[n] != null ? `set for everyone here (built-in: ${limitText(n, (q.builtin_defaults || {})[n])})` : "built-in default" })));
      const overrides = q.overrides || [];
      const table = overrides.length
        ? el("table", { class: "table access-quotas" },
            el("thead", {}, el("tr", {}, el("th", { text: "Who" }), ...QUOTA_NAMES.map((n) => el("th", { text: QUOTA_LABELS[n] || n })),
              el("th", { text: "Changed" }), el("th", { text: "" }))),
            el("tbody", {}, ...overrides.map((o) => el("tr", { "data-key": `quota-${o.identity}` },
              el("td", { class: "mono", text: o.identity }),
              ...QUOTA_NAMES.map((n) => el("td", { text: o.limits[n] == null ? `default (${limitText(n, q.defaults[n])})` : limitText(n, o.limits[n]) })),
              el("td", { title: o.updated_at ? fmtDate(o.updated_at) : "", text: `${o.updated_at ? timeAgo(o.updated_at) : ""}${o.updated_by ? ` by ${o.updated_by}` : ""}` }),
              el("td", { class: "row" },
                el("button", { class: "btn btn-sm", type: "button", text: "Edit", "aria-label": `Edit the quotas of ${o.identity}`, onClick: () => edit(o.identity, o.limits) }),
                el("button", { class: "btn btn-sm", type: "button", text: "Usage", "aria-label": `Show the usage of ${o.identity}`, onClick: () => showUsage(o.identity) }),
                el("button", { class: "btn btn-sm btn-danger", type: "button", text: "Clear", "aria-label": `Put ${o.identity} back on the defaults`, onClick: () => clear(o.identity) }))))))
        : emptyState({ small: true, icon: "◔", title: "No overrides", body: "Everyone has the defaults above." });
      const everyone = q.everyone || {};
      mount(box,
        el("div", { class: "row access-toolbar" }, el("h3", { text: "Defaults for everyone who is not an admin" }), el("span", { class: "spacer" }),
          el("button", { class: "btn btn-sm", type: "button", text: "Change defaults", onClick: () => edit(EVERYONE, everyone) })),
        el("p", { class: "dim small", text: defaultsText(q) }),
        defaults,
        el("p", { class: "dim small access-quota-hit", text: QUOTA_HIT_TEXT }),
        el("div", { class: "row access-toolbar" }, el("h3", { text: "Per-person overrides" }), el("span", { class: "spacer" }),
          el("button", { class: "btn btn-sm btn-primary", type: "button", text: "Add override", onClick: () => edit("", {}) })),
        table,
        usageBox);
    } catch (e) {
      if (alive()) mount(box, errorPanel(e, load));
    }
  }

  async function edit(identity, existing) {
    const forEveryone = identity === EVERYONE;
    const fields = [
      ...(identity ? [] : [{ name: "identity", label: "Who (identity)", required: true, placeholder: "alice",
        hint: "A key's owner (or key:<id>), an SSO identity (sso:…), a front-door user (<service>/<user id>) — the 'Acts as' column under People." }]),
      ...QUOTA_NAMES.map((n) => ({ name: n, label: QUOTA_LABELS[n] || n, type: "number", value: existing[n] ?? "",
        placeholder: "default" })),
    ];
    const v = await askForm(forEveryone ? "Defaults for everyone who is not an admin" : identity ? `Quotas for ${identity}` : "Add a quota override", fields, {
      message: forEveryone ? "A number sets the limit for everyone without their own (0 = no limit); blank goes back to the built-in default."
                           : "A number sets the limit (0 = no limit); blank keeps the default.", confirmText: "Save",
      validate: (vals) => quotaLimits(vals, existing).error || null,
    });
    if (!v || !alive()) return;
    const who = identity || String(v.identity).trim();
    const { limits } = quotaLimits(v, existing);
    try {
      await api.post("/admin/quotas/set", { identity: who, limits });
      toast(forEveryone ? "The defaults for everyone are saved." : `Quotas for ${who} saved.`, "ok");
    } catch (e) {
      fail("Could not save the quotas", e);
    }
    if (alive()) load();
  }

  async function clear(identity) {
    const yes = await askConfirm(`${identity} goes back to the default quotas.`, { title: "Clear this override?", confirmText: "Clear", danger: true });
    if (!yes || !alive()) return;
    try {
      await api.post("/admin/quotas/clear", { identity });
      toast(`${identity} is back on the defaults.`, "ok");
    } catch (e) {
      fail("Could not clear the override", e);
    }
    if (alive()) load();
  }

  async function showUsage(identity) {
    mount(usageBox, loading(`Loading the usage of ${identity}…`));
    try {
      const u = await api.get("/admin/quotas/usage", { query: { identity } });
      if (!alive()) return;
      mount(usageBox,
        el("h3", { text: `Usage — ${u.identity}` }),
        el("div", { class: "grid grid-3" }, ...Object.entries(u.limits || {}).map(([name, l]) => {
          const p = pressure(l);
          return statTile(QUOTA_LABELS[name] || name, usageText(name, l), {
            accent: p === "over" ? "err" : p === "near" ? "warn" : null,
            title: l.resets_at ? `resets ${fmtDate(l.resets_at)} (UTC day/month)` : "counts runs going now",
          });
        })));
    } catch (e) {
      if (alive()) mount(usageBox, errorPanel(e, () => showUsage(identity)));
    }
  }

  load();
}
