// §17.3034 — Usage: the caller's own quotas (GET /me/usage) — what they have used of each limit and when it
// resets. Every signed-in principal sees their own; an exempt admin is told so.
import * as api from "../api.js";
import { el, mount, fmtDate } from "../util.js";
import { errorPanel, loading, statTile } from "../components.js";

export const LABELS = {
  concurrent_jobs: "Job runs at once",
  jobs_per_day: "New jobs today",
  llm_usd_per_day: "Model spend today",
  llm_usd_per_month: "Model spend this month",
  research_per_day: "Research runs today",
};

/** "3 / 10", "$1.20 / $5.00", "2 (no limit)". */
export function usageText(name, l) {
  const money = name.startsWith("llm_usd");
  const f = (v) => (money ? `$${Number(v || 0).toFixed(2)}` : String(Math.round(Number(v || 0))));
  return l.unlimited ? `${f(l.used)} (no limit)` : `${f(l.used)} / ${f(l.limit)}`;
}

/** Near or over the limit: "over" at/above it, "near" at 80 %, else "". */
export function pressure(l) {
  if (l.unlimited || !(l.limit > 0)) return "";
  const r = Number(l.used || 0) / Number(l.limit);
  return r >= 1 ? "over" : r >= 0.8 ? "near" : "";
}

export default function usage(container, params, opts = {}) {
  let disposed = false;
  mount(container, loading("Loading your usage…"));
  (async () => {
    try {
      const u = await api.get("/me/usage");
      if (disposed) return;
      const tiles = Object.entries(u.limits || {}).map(([name, l]) => {
        const p = pressure(l);
        return statTile(LABELS[name] || name, usageText(name, l), {
          accent: p === "over" ? "err" : p === "near" ? "warn" : null,
          title: l.resets_at ? `resets ${fmtDate(l.resets_at)} (UTC day/month)` : "counts runs going now",
        });
      });
      mount(container,
        el("p", { class: "dim hub-lede", text: u.exempt
          ? `Signed in as ${u.identity} (admin): quotas do not apply to you.`
          : `Signed in as ${u.identity}. Over a limit, the engine refuses new work with a message naming the limit and when it resets.` }),
        el("div", { class: "grid grid-3" }, ...tiles));
    } catch (e) {
      if (!disposed) mount(container, errorPanel(e));
    }
  })();
  return () => { disposed = true; };
}
