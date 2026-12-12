// §17.2309 — Your systems: what the engine built, read off the host itself (GET /systems). Guests with
// their address, the services listening in each (a link when the LAN can reach it), the logins the
// engine holds for you (Reveal records each look), and the jobs that built or changed each guest. A
// guest the engine could not read says so — an unread guest is not a guest running nothing.
import * as api from "../api.js";
import { el, mount, timeAgo } from "../util.js";
import { loading, errorPanel, toast } from "../components.js";

/** Pure: the page's model — running guests first, then by id; counts for the summary line. */
export function systemsModel(data) {
  const guests = [...((data && data.guests) || [])].sort((a, b) =>
    (a.status === "running" ? 0 : 1) - (b.status === "running" ? 0 : 1) || Number(a.id) - Number(b.id));
  const running = guests.filter((g) => g.status === "running").length;
  const services = guests.reduce((n, g) => n + (g.services || []).length, 0);
  const reachable = guests.reduce((n, g) => n + (g.services || []).filter((s) => s.url).length, 0);
  return {
    guests, running, services, reachable,
    summary: guests.length
      ? `${guests.length} guest${guests.length === 1 ? "" : "s"} (${running} running) · ${services} service${services === 1 ? "" : "s"} listening, ${reachable} reachable on your network`
      : "",
    unread: (data && data.unread) || [],
    logins: (data && data.logins) || [],
    runner: (data && data.runner) || "",
    readAt: (data && data.read_at) || "",
  };
}

function loginRow(lg) {
  const shown = el("code", { class: "secret-shown hidden" });
  const btn = el("button", { class: "btn btn-sm", text: "Reveal" });
  btn.addEventListener("click", async () => {
    if (!shown.classList.contains("hidden")) { shown.textContent = ""; shown.classList.add("hidden"); btn.textContent = "Reveal"; return; }
    try {
      const v = await api.post(`/setup/secrets/${encodeURIComponent(lg.name)}/reveal`, {});
      shown.textContent = v.value || ""; shown.classList.remove("hidden"); btn.textContent = "Hide";
    } catch (e) { toast((e && (e.detail || e.message)) || "Could not reveal it", "err"); }
  });
  return el("div", { class: "row row-wrap sys-login" }, el("span", { class: "sys-login-hint", text: lg.hint || lg.name }),
    shown, el("span", { class: "spacer" }), btn);
}

// A guest's state in its own words: the job vocabulary would call a stopped guest "Cancelled".
const GUEST_STATE = { running: ["Running", "st-running"], stopped: ["Stopped", "st-cancelled"], paused: ["Paused", "st-paused"] };
function guestBadge(status) {
  const [text, cls] = GUEST_STATE[status] || [status || "unknown", "plain"];
  return el("span", { class: `badge ${cls}`, text });
}

function guestCard(g) {
  const svcs = (g.services || []).map((s) => el("li", { class: "sys-svc" },
    s.url ? el("a", { href: s.url, target: "_blank", rel: "noopener", text: s.name }) : el("span", { text: s.name }),
    el("span", { class: "mono faint", text: ` :${s.port}` }),
    s.local_only ? el("span", { class: "faint", text: " · this guest only" }) : null));
  return el("div", { class: `card card-pad sys-guest st-${g.status}` },
    el("div", { class: "row row-wrap sys-guest-head" },
      el("span", { class: "sys-guest-name", text: g.name }),
      el("span", { class: "mono faint", text: `${g.kind === "vm" ? "VM" : "CT"} ${g.id}` }),
      el("span", { class: "spacer" }),
      guestBadge(g.status)),
    g.ip ? el("div", { class: "mono sys-ip", text: g.ip }) : null,
    svcs.length ? el("ul", { class: "sys-svcs" }, ...svcs)
      : el("div", { class: "faint sys-none", text: g.unread ? g.unread : g.status === "running" ? "Nothing listening on the network." : "Stopped." }),
    g.unread && svcs.length ? el("div", { class: "faint", text: g.unread }) : null,
    (g.logins || []).length ? el("div", { class: "sys-logins" }, ...g.logins.map(loginRow)) : null,
    (g.jobs || []).length ? el("div", { class: "sys-jobs faint" }, "Built or changed by ",
      ...g.jobs.flatMap((j, i) => [i ? ", " : "", el("a", { href: `#/job/${j.id}`, text: j.title })])) : null);
}

export default function systems(container) {
  let disposed = false;
  const body = el("div", {}, loading("Reading your host…"));
  const sub = el("div", { class: "sub" });
  const refresh = el("button", { class: "btn btn-sm", text: "↻ Refresh", onClick: () => load(true) });
  mount(container,
    el("div", { class: "view-header" },
      el("div", {}, el("h1", { text: "Your systems" }), sub),
      el("div", { class: "header-actions" }, refresh)),
    body);

  async function load(fresh = false) {
    refresh.disabled = true;
    if (fresh) mount(body, loading("Reading your host…"));
    try {
      const m = systemsModel(await api.get("/systems", { query: fresh ? { refresh: true } : {} }));
      if (disposed) return;
      sub.textContent = m.runner
        ? `Read from ${m.runner} ${m.readAt ? timeAgo(m.readAt) : "just now"}. ${m.summary}`
        : "What the engine built, read off your host.";
      mount(body,
        ...m.unread.map((u) => el("div", { class: "card card-pad home-notice warn" }, el("span", { text: `Not read: ${u}.` }),
          el("a", { class: "btn btn-sm", href: "#/settings/machines", text: "Machines" }))),
        m.guests.length ? el("div", { class: "sys-grid" }, ...m.guests.map(guestCard)) : null,
        m.logins.length ? el("div", { class: "card card-pad sys-other-logins" },
          el("div", { class: "summary-title", text: "Other logins the engine set up for you" }),
          ...m.logins.map(loginRow)) : null,
        !m.guests.length && !m.unread.length ? el("div", { class: "card empty-state small" },
          el("p", { text: "No guests found on the host." })) : null);
    } catch (e) {
      if (!disposed) mount(body, errorPanel(e, () => load(true)));
    } finally {
      refresh.disabled = false;
    }
  }
  load();
  return () => { disposed = true; };
}
