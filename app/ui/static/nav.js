// The navigation model — the single source for the rail AND the command
// palette (which once kept its own drifting copy).
//
// UX overhaul (2026-09-27): three PLACES instead of nineteen destinations
// (§17.2309 added a fourth, Systems).
//   ◈ Home       — your jobs as next actions (was Dashboard + Jobs + Assistant
//                  + Approvals + Compare picker)
//   ▣ Systems    — what the engine built, read off the host
//   ◉ Knowledge  — the corpus: search, research runs, library, schedules
//   ⚙ Settings   — models, capabilities, status, costs, traces, alerts, config
// Everything else is a STAGE of a job (#/job/:id/<stage>) or a tab inside a
// place. `PAGES` lists every jumpable page for the palette, tabs included.
//
// adminOnly notes (unchanged):
// - the native chat (§17.815) rides /v1, admin-only BY DESIGN; it is the
//   "Ask the engine" verb on New idea now, offered only to an admin key.
// - models/config (§17.816): global engine config; writes are require_admin.
// - setup (§17.817): the wizard writes model roles via the models API.
export const NAV_GROUPS = [
  {
    label: "Places",
    items: [
      { id: "home", path: "/", label: "Home", icon: "◈" },
      // §17.2309 — what the engine built, read off the host: guests, addresses, services, logins
      { id: "systems", path: "/systems", label: "Systems", icon: "▣" },
      { id: "knowledge", path: "/knowledge", label: "Knowledge", icon: "◉" },
      { id: "settings", path: "/settings", label: "Settings", icon: "⚙" },
    ],
  },
];

/** Flat item list in display order (route highlighting, the rail). */
export const NAV = NAV_GROUPS.flatMap((g) => g.items);

/** Every page the palette can jump to: the places plus their tabs. */
export const PAGES = [
  { id: "new", path: "/new", label: "New idea", icon: "＋" },
  ...NAV,
  { id: "knowledge-search", path: "/knowledge/search", label: "Knowledge · Search", icon: "◉" },
  { id: "knowledge-research", path: "/knowledge/research", label: "Knowledge · Research", icon: "◎" },
  { id: "knowledge-library", path: "/knowledge/library", label: "Knowledge · Library", icon: "❒" },
  { id: "knowledge-schedules", path: "/knowledge/schedules", label: "Knowledge · Schedules", icon: "◷" },
  { id: "knowledge-templates", path: "/knowledge/templates", label: "Knowledge · Templates", icon: "❏" },   // §17.3056
  { id: "settings-models", path: "/settings/models", label: "Settings · Models", icon: "⚙", adminOnly: true },
  { id: "settings-machines", path: "/settings/machines", label: "Settings · Machines", icon: "▤", adminOnly: true },
  { id: "settings-capabilities", path: "/settings/capabilities", label: "Settings · Capabilities", icon: "⚡", adminOnly: true },
  { id: "settings-status", path: "/settings/status", label: "Settings · Status", icon: "●" },
  { id: "settings-costs", path: "/settings/costs", label: "Settings · Costs", icon: "◍" },
  { id: "settings-traces", path: "/settings/traces", label: "Settings · Traces", icon: "≣", adminOnly: true },
  { id: "settings-alerts", path: "/settings/alerts", label: "Settings · Alerts", icon: "⚑", adminOnly: true },
  { id: "settings-config", path: "/settings/config", label: "Settings · Config", icon: "☰", adminOnly: true },
  { id: "settings-audit", path: "/settings/audit", label: "Settings · Audit log", icon: "⚖", adminOnly: true },
  { id: "settings-access-keys", path: "/settings/access/keys", label: "Settings · Access · Keys", icon: "🔑", adminOnly: true },       // §17.3141
  { id: "settings-access-people", path: "/settings/access/people", label: "Settings · Access · People", icon: "👤", adminOnly: true },
  { id: "settings-access-quotas", path: "/settings/access/quotas", label: "Settings · Access · Quotas", icon: "◔", adminOnly: true },
  { id: "settings-access-owui", path: "/settings/access/owui", label: "Settings · Access · Open WebUI", icon: "◫", adminOnly: true },   // §17.3180
  { id: "settings-network", path: "/settings/network", label: "Settings · Network (phones and other devices)", icon: "📶", adminOnly: true },   // §17.3168
  { id: "settings-usage", path: "/settings/usage", label: "Settings · Usage", icon: "◔" },
  { id: "settings-scorecard", path: "/settings/scorecard", label: "Settings · Scorecard", icon: "▥" },   // §17.3133
  { id: "settings-about", path: "/settings/about", label: "Settings · About", icon: "ⓘ" },   // §17.3130
  { id: "settings-preferences", path: "/settings/preferences", label: "Settings · Preferences", icon: "◐" },
  { id: "setup", path: "/setup", label: "Setup wizard", icon: "✓", adminOnly: true },
];

// Which place a route belongs to (rail highlight). Job pages and the composer
// are Home's; the old per-page routes map onto the place that now holds them.
export const PLACE_OF = {
  "": "home", home: "home", new: "home", chat: "home", job: "home", jobs: "home",
  approvals: "home", assist: "home", compare: "home",
  systems: "systems",
  knowledge: "knowledge", research: "knowledge", rag: "knowledge", library: "knowledge", schedules: "knowledge",
  templates: "knowledge",
  settings: "settings", models: "settings", costs: "settings", traces: "settings", alerts: "settings",
  capabilities: "settings", setup: "settings", config: "settings", audit: "settings", usage: "settings", access: "settings",
  scorecard: "settings", about: "settings",
};

export function placeOf(path) {
  const seg = String(path || "/").split("/").filter(Boolean)[0] || "";
  return PLACE_OF[seg] || "home";
}
