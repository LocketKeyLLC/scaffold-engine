// §17.3168 — Settings › Network (admin): use the engine from your phone and other devices at home, in plain words.
//
// One read (GET /network, app/routers/network.py) says where the engine is reachable (by name, and this computer's
// address today), whether the name service and the firewall protection work, who may connect, and what is wrong --
// each problem with what it means and what to click or run. Changes (PUT /network/access, POST
// /network/access/this-device, POST /network/republish) are written to the list the host's firewall watches, and
// apply within seconds; no terminal, no password. QR codes are drawn here (../qr.js), never by an outside service.
import * as api from "../api.js";
import { el, mount, copy, timeAgo, errWithHint } from "../util.js";
import { askConfirm, askForm, errorPanel, loading, toast } from "../components.js";
import { qrSvg } from "../qr.js";

// ── pure helpers (tested in tests/ui/qr_network.test.mjs) ─────────────────

/** True when devices can rely on the NAME right now (else the page leads with the address). */
export function nameWorks(st) {
  const ns = (st && st.name_service) || {};
  return !!(ns.fresh && ns.publisher && ns.publisher.running);
}

/** The URL a phone should open: the name when it works, else this computer's address today. */
export function phoneUrl(st) {
  const base = nameWorks(st) || !st.address_url ? st.name_url : st.address_url;
  return `${String(base || "").replace(/\/+$/, "")}/ui/`;
}

/** The status lines, each { label, text, tone: ok|warn|bad }. */
export function statusLines(st) {
  const ns = st.name_service || {};
  const pr = st.protection || {};
  const lines = [];
  if (!ns.present) lines.push({ label: "Name service", text: "not set up", tone: "bad" });
  else if (!ns.fresh) lines.push({ label: "Name service", text: `stopped (last seen ${timeAgo(ns.updated_at)})`, tone: "bad" });
  else if (!(ns.publisher || {}).running) lines.push({ label: "Name service", text: `running, but ${st.name} is not announced`, tone: "warn" });
  else lines.push({ label: "Name service", text: `running — ${st.name} points at this computer`, tone: "ok" });
  if (!pr.present) lines.push({ label: "Protection", text: "not installed", tone: "bad" });
  else if (!pr.ok) lines.push({ label: "Protection", text: "kept the previous rules — the last change was refused", tone: "bad" });
  else lines.push({ label: "Protection", text: `active (applied ${timeAgo(pr.applied_at)})`, tone: "ok" });
  lines.push(st.previous_address
    ? { label: "Last address change", text: `${timeAgo(st.changed_at)}: ${st.previous_address} → ${st.address}. ${st.name} followed it; nothing to do.`, tone: "ok" }
    : { label: "Last address change", text: st.changed_at ? `none since ${timeAgo(st.changed_at)}` : "none seen yet", tone: "ok" });
  return lines;
}

/** The PUT /network/access body for the current list with `change` applied. */
export function accessBody(st, change = {}) {
  const acc = st.access || {};
  const devices = (change.devices || acc.devices || []).map((d) => ({ address: d.address, label: d.label || "" }));
  return {
    enabled: change.enabled ?? !!acc.enabled,
    any_home_device: change.any_home_device ?? !!acc.home_network,
    devices,
  };
}

/** A device address the server will accept (it re-checks): dotted IPv4, optionally /prefix. */
export function looksLikeAddress(v) {
  const s = String(v || "").trim();
  const m = s.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?:\/(\d{1,2}))?$/);
  return !!m && m.slice(1, 5).every((o) => Number(o) <= 255) && (m[5] == null || Number(m[5]) <= 32);
}

// ── rendering ──────────────────────────────────────────────────────────────

function copyButton(text, what) {
  return el("button", { class: "btn btn-sm btn-ghost", type: "button", text: "⧉ Copy", "aria-label": `Copy ${what}`,
    onClick: async () => toast((await copy(text)) ? `Copied ${text}` : "The browser refused the clipboard.", "ok") });
}

function qrBlock(url, caption) {
  return el("figure", { class: "qr-figure" },
    el("div", { class: "qr-code", html: qrSvg(url, { label: `QR code for ${url}` }) }),
    el("figcaption", { class: "dim small", text: caption }));
}

function problemCard(p, onAction) {
  const fix = p.fix || null;
  let action = null;
  if (fix && fix.kind === "command") {
    action = el("div", { class: "net-fix" },
      el("div", { class: "dim small", text: fix.note }),
      el("div", { class: "row row-wrap" }, el("code", { class: "mono", text: fix.command }), copyButton(fix.command, "the command")));
  } else if (fix && fix.kind === "button") {
    action = el("button", { class: "btn btn-sm", type: "button", text: fix.label, onClick: () => onAction(fix.action) });
  } else if (fix && fix.kind === "edit") {
    action = el("div", { class: "dim small", text: fix.note });
  }
  return el("div", { class: `card card-pad net-problem net-${p.severity}`, role: p.severity === "error" ? "alert" : "status", "data-code": p.code },
    el("div", { class: "pref-title", text: p.title }),
    el("p", { class: "dim", text: p.means }),
    action);
}

export function networkView(st, { onChange, onAction, onAddThis, onAddAddress, onRemove } = {}) {
  const problems = st.problems || [];
  if (!st.shared) {
    return el("div", { class: "net-page" },
      el("p", { text: "Use the engine from your phone, a tablet or another computer at home." }),
      ...problems.map((p) => problemCard(p, onAction)));
  }
  const works = nameWorks(st);
  const acc = st.access || {};
  const editable = !!st.can_change;
  const reach = el("div", { class: "card card-pad net-reach" },
    el("div", { class: "pref-title", text: "Reachable on your network" }),
    works
      ? el("p", {}, "Open ", el("a", { href: st.name_url + "/ui/", text: st.name_url }), " on any device at home",
          st.address ? ` (this computer is at ${st.address} today; the name keeps working when that changes).` : ".")
      : el("p", {}, "Use ", el("strong", {}, el("a", { href: st.address_url + "/ui/", text: st.address_url || "this computer's address" })),
          ` for now — ${st.name} is not working at the moment (see below). This address can change when the router `
          + "restarts; the name will not, once it works again."),
    el("div", { class: "row row-wrap" },
      el("code", { class: "mono", text: works ? st.name_url : st.address_url || st.name_url }),
      copyButton(works ? st.name_url : st.address_url || st.name_url, "the address"),
      works && st.address_url ? el("code", { class: "mono dim", text: st.address_url }) : null,
      works && st.address_url ? copyButton(st.address_url, "this computer's address today") : null),
    qrBlock(phoneUrl(st), "Point your phone's camera here to open the console. You'll sign in with the engine's key."));
  const status = el("div", { class: "card card-pad net-status" },
    ...statusLines(st).map((l) => el("div", { class: `pref-row net-line net-${l.tone}` },
      el("div", { class: "pref-text" }, el("div", { class: "pref-title", text: l.label }), el("div", { class: "dim pref-body", text: l.text })))));

  const toggle = el("input", { type: "checkbox", id: "net-enabled", disabled: !editable });
  toggle.checked = !!acc.enabled;
  toggle.addEventListener("change", () => onChange({ enabled: toggle.checked }));
  const anyHome = el("input", { type: "radio", name: "net-who", id: "net-any", disabled: !editable || !acc.enabled });
  const listed = el("input", { type: "radio", name: "net-who", id: "net-listed", disabled: !editable || !acc.enabled });
  anyHome.checked = !!acc.home_network;
  listed.checked = !acc.home_network;
  anyHome.addEventListener("change", () => anyHome.checked && onChange({ any_home_device: true }));
  listed.addEventListener("change", () => listed.checked && onChange({ any_home_device: false }));
  const me = st.this_device || {};
  const addThis = el("button", { class: "btn btn-sm", type: "button", text: "Add this device",
    disabled: !editable || me.is_engine_host || me.allowed || !me.address,
    title: me.is_engine_host ? "This is the engine's own computer: it can always use the engine." : me.allowed ? "This device is already allowed." : "",
    onClick: () => onAddThis() });
  const addOther = el("button", { class: "btn btn-sm btn-ghost", type: "button", text: "Add a device by its address", disabled: !editable,
    onClick: () => onAddAddress() });
  const rows = (acc.devices || []).map((d) => el("tr", { "data-key": d.address },
    el("td", { class: "mono", text: d.address }), el("td", { text: d.label || "—" }),
    el("td", { class: "dim", text: d.added_at ? timeAgo(d.added_at) : "" }),
    el("td", {}, el("button", { class: "btn btn-sm btn-ghost", type: "button", text: "Remove", disabled: !editable,
      "aria-label": `Remove ${d.label || d.address}`, onClick: () => onRemove(d) }))));
  const who = el("div", { class: "card card-pad net-access" },
    el("div", { class: "pref-row" },
      el("div", { class: "pref-text" },
        el("label", { for: "net-enabled", class: "pref-title", text: "Let devices on my network use the engine" }),
        el("div", { class: "dim pref-body", text: "Off: only this computer can use it. On: the devices you choose below can, and they still need the engine's key to sign in." })),
      el("div", { class: "pref-controls" }, toggle)),
    editable ? null : el("p", { class: "dim small", text: "These settings can be changed once the protection is installed (see above)." }),
    el("div", { class: "form-field form-check" }, anyHome,
      el("label", { for: "net-any", text: `Any device on my home network${st.network ? ` (${st.network})` : ""} — the engine's key is still required` })),
    el("div", { class: "form-field form-check" }, listed, el("label", { for: "net-listed", text: "Only the devices listed below" })),
    el("table", { class: "table net-devices" },
      el("thead", {}, el("tr", {}, el("th", { text: "Address" }), el("th", { text: "Device" }), el("th", { text: "Added" }), el("th", { text: "" }))),
      el("tbody", {}, rows.length ? rows : el("tr", {}, el("td", { colspan: "4", class: "dim", text: "No devices listed." })))),
    el("div", { class: "row row-wrap" }, addThis, addOther),
    me.address ? el("p", { class: "dim small", text: me.is_engine_host ? "You are on the engine's own computer." : `This device's address: ${me.address}${me.allowed ? " (allowed)" : ""}.` }) : null);
  const notif = st.notifications_url
    ? el("div", { class: "card card-pad net-notify" },
        el("div", { class: "pref-title", text: "Notifications on your phone" }),
        el("p", { class: "dim", text: "Install the free ntfy app, choose “Subscribe to topic”, then scan this code (or paste the address). The engine tells you there when a job needs you." }),
        el("div", { class: "row row-wrap" }, el("code", { class: "mono", text: st.notifications_url }), copyButton(st.notifications_url, "the notifications address")),
        qrBlock(st.notifications_url, "Scan with the ntfy app to get the engine's notifications."))
    : null;
  return el("div", { class: "net-page" }, ...problems.map((p) => problemCard(p, onAction)), reach, status, who, notif);
}

export default function network(container) {
  let disposed = false;
  let st = null;
  const render = () => { if (!disposed && st) mount(container, networkView(st, handlers)); };
  const save = async (fn, okText) => {
    try {
      st = await fn();
      render();
      toast(okText, "ok");
    } catch (e) {
      toast(errWithHint(e), "error");
    }
  };
  const handlers = {
    onChange: (change) => save(() => api.put("/network/access", accessBody(st, change)),
      "Saved. The firewall applies it within a few seconds."),
    onAction: (action) => {
      if (action === "republish") save(() => api.post("/network/republish", {}), "Asked the name service to announce the name again.");
    },
    onAddThis: async () => {
      const v = await askForm("Add this device", [{ name: "label", label: "What is it?", placeholder: "e.g. Dana's phone" }],
        { message: `This lets the device you are using now (${(st.this_device || {}).address}) use the engine. It still needs the key.`, confirmText: "Add" });
      if (v) save(() => api.post("/network/access/this-device", { label: v.label.trim() }), "Added this device.");
    },
    onAddAddress: async () => {
      const v = await askForm("Add a device", [
        { name: "address", label: "Its address", placeholder: "e.g. 192.0.2.25", required: true,
          hint: "Shown in the device's Wi-Fi settings (IP address), or in your router's list of devices." },
        { name: "label", label: "What is it?", placeholder: "e.g. the living-room tablet" },
      ], { confirmText: "Add", validate: (x) => (looksLikeAddress(x.address) ? null : "That is not an address like 192.0.2.25.") });
      if (!v) return;
      const devices = [...((st.access || {}).devices || []), { address: v.address.trim(), label: v.label.trim() }];
      save(() => api.put("/network/access", accessBody(st, { devices })), `Added ${v.address.trim()}.`);
    },
    onRemove: async (d) => {
      const ok = await askConfirm(`${d.label || d.address} will no longer be able to use the engine.`, { title: "Remove this device?", confirmText: "Remove" });
      if (!ok) return;
      const devices = ((st.access || {}).devices || []).filter((x) => x.address !== d.address);
      save(() => api.put("/network/access", accessBody(st, { devices })), `Removed ${d.label || d.address}.`);
    },
  };
  const load = async () => {
    try {
      st = await api.get("/network");
      render();
    } catch (e) {
      if (!disposed) mount(container, errorPanel(e, load));
    }
  };
  mount(container, loading("Reading the engine's network settings…"));
  load();
  return () => { disposed = true; };
}
