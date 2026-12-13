// Command palette (Ctrl/Cmd-K). A global overlay for jumping between views and
// opening a job by search. Mounted once into document.body (idempotent — the
// chrome can rebuild across the connect gate). Injection-safe: every row is
// built with el() and job titles set via text, never innerHTML.
import * as api from "./api.js";
import * as router from "./router.js";
import { el, mount, shortId, debounce } from "./util.js";
import { PAGES } from "./nav.js";
import { paletteActions } from "./palette_actions.js";
import { openDialog } from "./components.js";

// Every page is jumpable — derived from the shared nav model (this file used
// to keep its own copy, which drifted to 10 of 18 views). PAGES lists the
// places AND their tabs. Admin-only entries are filtered at rebuild time
// against the cached principal (§17.815).
function navCommands() {
  const p = api.principal();
  return PAGES.filter((n) => !n.adminOnly || p?.is_admin !== false);
}

// Subsequence fuzzy score; -1 if `q` is not a subsequence of `text`.
function fuzzy(q, text) {
  if (!q) return 0;
  q = q.toLowerCase();
  text = text.toLowerCase();
  let ti = 0,
    score = 0,
    streak = 0;
  for (const ch of q) {
    const idx = text.indexOf(ch, ti);
    if (idx === -1) return -1;
    streak = idx === ti ? streak + 1 : 0;
    score += 1 + streak;
    ti = idx + 1;
  }
  return score;
}

// Route a searched job to its most relevant view by status.
//
// §17.895 — all THREE targets here (`/approvals/:id`, `/output/:id`,
// `/dag/:id`) were retired by §17.859's move to the job hub, so every job jump
// from the palette matched no route and fell through `setNotFound` to the
// Dashboard. One job, one URL: #/job/:id[/tab].
function routeForJob(j) {
  // Pre-approval statuses: Overview IS the gate (job_hub.GATE_STATUSES).
  if (["pending", "refining", "awaiting_confirmation"].includes(j.status))
    return `/job/${j.id}`;   // the job page opens on the approval stage
  if (j.status === "completed") return `/job/${j.id}/output`;
  if (["awaiting_assist", "awaiting_decision", "assisted_paused", "assisted_executing",
       "assisted_running", "running"].includes(j.status))
    return `/job/${j.id}/run`;
  return `/job/${j.id}/plan`;
}

let mounted = false;

export function mountCommandPalette() {
  if (mounted) return;
  mounted = true;

  let open = false;
  let curQuery = "";
  let jobItems = [];
  let items = [];
  let activeIdx = 0;

  // §17.2762 (review-1212 clients3-13) — the WAI-ARIA APG combobox-in-a-dialog: the panel is a modal
  // dialog (openDialog: role, aria-modal, focus trap, focus returned to the opener on close), the input
  // a combobox that owns a listbox of options and names the active one via aria-activedescendant, so
  // a screen reader hears the option Arrow keys move to.
  const input = el("input", { class: "cmdk-input", type: "text", placeholder: "Jump to a view or search a job…", "aria-label": "Jump to a view or search a job", autocomplete: "off", spellcheck: "false",
    role: "combobox", "aria-expanded": "false", "aria-controls": "cmdk-listbox", "aria-autocomplete": "list" });
  const list = el("div", { class: "cmdk-list", id: "cmdk-listbox", role: "listbox", "aria-label": "Results" });
  const panel = el("div", { class: "cmdk-panel" }, el("div", { class: "cmdk-input-wrap" }, el("span", { class: "cmdk-kbd", text: "⌘K", "aria-hidden": "true" }), input), list);
  let dialog = null;
  const overlay = el("div", { class: "cmdk-overlay hidden" }, panel);
  document.body.append(overlay);

  overlay.addEventListener("mousedown", (e) => {
    if (e.target === overlay) close();
  });
  input.addEventListener("input", () => {
    curQuery = input.value;
    jobItems = [];
    rebuild();
    if (curQuery.trim()) searchJobs(curQuery);
  });

  const searchJobs = debounce(async (q) => {
    if (q !== curQuery) return; // stale
    try {
      const res = await api.get("/jobs", { query: { q: q.trim(), limit: 8 } });
      if (q !== curQuery) return;
      jobItems = (res.jobs || []).map((j) => ({
        label: j.title || "(untitled)",
        hint: `${shortId(j.id)} · ${j.status}`,
        run: () => router.navigate(routeForJob(j)),
      }));
      rebuild();
    } catch (e) {
      // §17.1117 (ledger U-9) — a failed job search used to leave the static
      // items and nothing else, indistinguishable from "no matching jobs".
      if (q !== curQuery) return;
      jobItems = [{ label: "Job search failed", hint: (e && (e.detail || e.message)) || "engine unreachable", run: () => {} }];
      rebuild();
    }
  }, 250);

  function rebuild() {
    const q = curQuery.trim();
    // §17.2199 — the open view's own actions (palette_actions.js) come first: on the walkthrough,
    // Ctrl-K → "park" reaches ⏸ Park this step… without opening the ⋯ menu.
    const actions = paletteActions().map((a) => ({ label: a.label, hint: a.hint || "this view", run: a.run, score: fuzzy(q, a.label) }))
      .filter((c) => q === "" || c.score >= 0)
      .sort((a, b) => b.score - a.score);
    const statics = navCommands().map((c) => ({ label: c.label, hint: "page", run: () => router.navigate(c.path), score: fuzzy(q, c.label) }))
      .filter((c) => q === "" || c.score >= 0)
      .sort((a, b) => b.score - a.score);
    items = [...actions, ...statics, ...jobItems];
    if (activeIdx >= items.length) activeIdx = Math.max(0, items.length - 1);
    renderList();
  }

  function renderList() {
    if (!items.length) {
      mount(list, el("div", { class: "cmdk-empty", role: "presentation", text: "No matches." }));
      input.removeAttribute("aria-activedescendant");
      return;
    }
    mount(
      list,
      ...items.map((it, i) =>
        el(
          "div",
          {
            class: "cmdk-item" + (i === activeIdx ? " active" : ""),
            id: `cmdk-opt-${i}`,
            role: "option",
            "aria-selected": i === activeIdx ? "true" : "false",
            onMousedown: (e) => {
              e.preventDefault();
              select(i);
            },
            onMouseenter: () => {
              activeIdx = i;
              highlight();
            },
          },
          el("span", { class: "cmdk-item-label", text: it.label }),
          el("span", { class: "cmdk-item-hint", text: it.hint || "" })
        )
      )
    );
    input.setAttribute("aria-activedescendant", `cmdk-opt-${activeIdx}`);
  }

  function highlight() {
    const rows = list.querySelectorAll(".cmdk-item");
    rows.forEach((r, i) => {
      r.classList.toggle("active", i === activeIdx);
      r.setAttribute("aria-selected", i === activeIdx ? "true" : "false");
      if (i === activeIdx && typeof r.scrollIntoView === "function") r.scrollIntoView({ block: "nearest" });
    });
    if (rows.length) input.setAttribute("aria-activedescendant", `cmdk-opt-${activeIdx}`);
  }

  function select(i) {
    const it = items[i];
    if (!it) return;
    close();
    it.run();
  }

  function openPalette() {
    if (open) { input.focus(); return; }
    open = true;
    overlay.classList.remove("hidden");
    input.value = "";
    curQuery = "";
    jobItems = [];
    activeIdx = 0;
    rebuild();
    input.setAttribute("aria-expanded", "true");
    dialog = openDialog(panel, { label: "Command palette", onClose: close, initialFocus: input });
  }

  function close() {
    if (!open) return;
    open = false;
    overlay.classList.add("hidden");
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
    const d = dialog;
    dialog = null;
    if (d) d.close();   // focus goes back to what had it before the palette opened
  }

  function toggle() {
    open ? close() : openPalette();
  }

  // §17.2301 — the rail's Search button opens the palette without a shortcut.
  window.addEventListener("scaffold:palette", () => openPalette());
  window.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      toggle();
      return;
    }
    if (!open) return;
    if (e.key === "Escape") {
      e.preventDefault();
      close();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      activeIdx = Math.min(items.length - 1, activeIdx + 1);
      highlight();
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      activeIdx = Math.max(0, activeIdx - 1);
      highlight();
    } else if (e.key === "Enter") {
      e.preventDefault();
      select(activeIdx);
    }
  });
}
