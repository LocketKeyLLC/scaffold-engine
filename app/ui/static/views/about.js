// §17.3130 — Settings › About: which engine this console talks to (version, the deployed commit with a copy button)
// and whether this tab's console is the one the engine serves now. Every signed-in principal sees it: /auth/whoami is
// keyed, so nothing here reaches a caller without a key. Read FRESH, not from the boot-time cache — a tab left open
// across a deploy is exactly the case the console-build comparison exists for.
import * as api from "../api.js";
import { el, mount, copy } from "../util.js";
import { errorPanel, loading, toast } from "../components.js";
import { UI_BUILD } from "../prefs.js";
import { bareCommit, consoleSkew, shortSha, UNKNOWN } from "../engine_build.js";

const row = (title, body, ...controls) => el("div", { class: "pref-row" },
  el("div", { class: "pref-text" }, el("div", { class: "pref-title", text: title }),
    body == null ? null : el("div", { class: "dim pref-body", text: body })),
  el("div", { class: "row row-wrap pref-controls" }, ...controls));

/** §17.3168 — where devices at home reach the engine: the name, with this computer's address today as the fallback. */
export function lanRow(lan) {
  if (!lan || !lan.shared) {
    return row("On your network", "Only this computer can use the engine. To use it from your phone, see Settings › Network.");
  }
  const url = lan.url || "";
  const body = `Reachable on your network at ${url}${lan.address ? ` (currently ${lan.address})` : ""}.`
    + (lan.name_ok ? "" : ` The name is not working right now: use ${lan.address_url || "this computer's address"} — details in Settings › Network.`);
  const copyBtn = (text, what) => el("button", { class: "btn btn-sm btn-ghost", type: "button", text: "⧉ Copy", "aria-label": `Copy ${what}`,
    onClick: async () => toast((await copy(text)) ? `Copied ${text}` : "The browser refused the clipboard.", "ok") });
  return row("On your network", body, url ? copyBtn(url, "the engine's address by name") : null,
    lan.address_url ? copyBtn(lan.address_url, "the engine's address today") : null);
}

/** The About card for a whoami body (exported for the node lane). */
export function aboutCard(who, uiBuild = UI_BUILD) {
  const eng = (who && who.engine) || {};
  const full = bareCommit(eng.commit);
  const skew = consoleSkew(uiBuild, who && who.ui_build);
  const commitControls = full
    ? [el("code", { class: "mono about-sha", title: full, text: shortSha(full) }),
       el("button", { class: "btn btn-sm btn-ghost", type: "button", text: "⧉ Copy", "aria-label": "Copy the full deployed commit",
         onClick: async () => toast((await copy(eng.commit)) ? `Copied ${eng.commit}` : "The browser refused the clipboard.", "ok") })]
    : [el("span", { class: "dim", text: UNKNOWN })];
  return el("div", { class: "card card-pad pref-card about-card" },
    row("Engine version", eng.version && eng.version !== UNKNOWN ? eng.version : "unknown — the image was built without a version stamp"),
    row("Deployed commit",
      full
        ? (eng.dirty ? "Built from a checkout with local changes on top of this commit." : "The commit this engine was built from.")
        : "The image was built without a commit stamp (scripts/deploy.sh and make build pass it).",
      ...commitControls),
    lanRow(who && who.lan),
    row("Console build",
      who && who.ui_build && who.ui_build !== UNKNOWN
        ? `This tab: ui ${uiBuild}. The engine serves: ui ${who.ui_build}.`
        : `This tab: ui ${uiBuild}. The engine did not say which console it serves.`),
    skew ? el("div", { class: "about-skew", role: "status" },
      el("span", { text: skew }), " ",
      el("button", { class: "btn btn-sm", type: "button", text: "Reload", onClick: () => location.reload() })) : null);
}

export default function about(container) {
  let disposed = false;
  mount(container, loading("Asking the engine which build it is…"));
  const load = async () => {
    try {
      const who = await api.get("/auth/whoami");
      if (!disposed) mount(container, aboutCard(who));
    } catch (e) {
      if (!disposed) mount(container, errorPanel(e, load));
    }
  };
  load();
  return () => { disposed = true; };
}
