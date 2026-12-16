// §17.816 (plan 5.4a) — Models view: live per-role model config over the
// §17.813 API. Shows every role with its effective model + provenance
// (override / env / default); switchable roles get Set / Reset / Probe.
// Writes are admin-only server-side; the view hides the controls for a
// non-admin identity (display hygiene — the server still enforces).
//
// §17.900 — the view now owns CONNECTIONS as well as roles. Before this, the
// page could only re-point a role at a pulled Ollama tag: provider was env-only
// and `PUT /models/roles/{role}` rejected anything absent from the Ollama tag
// list, so ChatGPT/Claude/HF were unreachable from the UI even though the
// providers worked. Two sections now:
//   1. Connections — paste a key, test it, see which backends are live.
//   2. Roles — per-role provider dropdown + a model picker scoped to it.
// Model lists are fetched per provider and cached for the life of the view, so
// switching a role's provider re-scopes its picker without a page reload.
//
// §17.3090–3093 — undo. Every role write records a change-set (§17.2920); this
// view now lists the recent ones (GET /models/changes) with an Undo per
// eligible change, and a Set / Reset toast offers Undo for a while. Both run
// ONE flow (undoChange): a dry run first (POST /models/undo dry_run) whose
// preview the confirm lists role by role (current → restored), then the real
// undo naming that change_set_id. A refusal renders in words: a 409 drift
// names each role with its expected and current value; a profile's change
// says to turn the profile off (and offers to). Admin only — the endpoints are
// require_admin, so a user principal never sees the section or the action.
import * as api from "../api.js";
import { el, mount, timeAgo, fmtDate, shortId } from "../util.js";
import { errorPanel, loading, toast, askConfirm } from "../components.js";

/** How many change-sets the history shows, and how long a write's toast offers Undo. */
export const HISTORY_LIMIT = 10;
export const UNDO_WINDOW_MS = 10000;

/** The short name a role reads as (model_planner → planner). */
export function roleToken(role) {
  return role === "model_embedder_pipeline" ? "embedder" : String(role || "").replace(/^model_/, "");
}

/** A change-set's per-role value ({model, provider} | null) in words; null is "no override" (the env default). */
export function valueText(v) {
  if (v == null) return "env default";
  if (typeof v === "string") return v;
  const model = v.model || "?";
  return v.provider ? `${v.provider}/${model}` : model;
}

const SCOPE_LABEL = {
  role: "Role change", "roles-reset": "Reset all roles", proposal: "Accepted proposal",
  profile: "Profile applied", "profile-off": "Profile turned off", undo: "Undo",
};
export function scopeLabel(scope) {
  return SCOPE_LABEL[scope] || String(scope || "change");
}

/** Each role a change-set touched, before → after, sorted by role. */
export function changeLines(cs) {
  return Object.keys((cs && cs.changes) || {}).sort().map((role) => {
    const ch = cs.changes[role] || {};
    return `${roleToken(role)}: ${valueText(ch.before)} → ${valueText(ch.after)}`;
  });
}

/** A dry run's preview: each role's value now → the value the undo restores. The dry run passed the drift
 *  check, so "now" is exactly what the change set (its after-image). */
export function undoPreviewLines(dry) {
  const restore = (dry && dry.restore) || {};
  const changes = (dry && dry.undone && dry.undone.changes) || {};
  return Object.keys(restore).sort().map((role) =>
    `${roleToken(role)}: ${valueText((changes[role] || {}).after)} → ${valueText(restore[role])}`);
}

/** Classify a POST /models/undo refusal from the server's structured detail ({message, drifted, change_set}). */
export function undoRefusal(e) {
  const d = e && e.data && typeof e.data === "object" && !Array.isArray(e.data) ? e.data : {};
  const message = (typeof d.message === "string" && d.message) || (e && (e.detail || e.message)) || "undo failed";
  const drifted = d.drifted && typeof d.drifted === "object" ? d.drifted : {};
  if (e && e.status === 409 && Object.keys(drifted).length) {
    return { kind: "drift", message, drifted: Object.keys(drifted).sort().map((role) => ({
      role, expected: drifted[role] && drifted[role].expected, current: drifted[role] && drifted[role].current })) };
  }
  const scope = d.change_set && d.change_set.scope;
  if (e && e.status === 409 && typeof scope === "string" && scope.startsWith("profile")) return { kind: "profile", message };
  if (e && e.status === 409) return { kind: "refused", message };
  if (e && e.status === 404) return { kind: "missing", message };
  return { kind: "error", message };
}

/** The refusal as plain lines (the toast fallback when the view is gone, and the panel's text). */
export function refusalLines(ref) {
  if (ref.kind === "drift") {
    return ["Undo refused: these roles changed after that change, and an undo never overwrites a later change.",
      ...ref.drifted.map((d) => `${roleToken(d.role)}: expected ${valueText(d.expected)}, now ${valueText(d.current)}`)];
  }
  if (ref.kind === "profile") {
    return ["That change came from a profile. A profile also sets other settings, so it is undone by turning the " +
            "profile off, which restores all of them."];
  }
  if (ref.kind === "missing") return [`Nothing to undo: ${ref.message}`];
  return [`Undo refused: ${ref.message}`];
}

function sourceBadge(source) {
  const cls = { override: "warn", env: "ok", default: "" }[source] || "";
  return el("span", { class: `badge ${cls}`, text: source });
}

// Provider → how the operator gets models onto it. Shown under the key field so
// "plug and play" includes knowing what to plug in.
const PROVIDER_HELP = {
  ollama:
    "Local models. Pull one with `ollama pull <model>` — a GGUF from HuggingFace " +
    "works too: `ollama pull hf.co/<user>/<repo>`. No key needed.",
  openai: "Your OpenAI API key. Find it at platform.openai.com → API keys.",
  anthropic: "Your Anthropic API key. Find it at console.anthropic.com → API keys.",
  huggingface:
    "A HuggingFace access token (hf.co → Settings → Access Tokens) for HOSTED " +
    "inference. To run a HF model locally instead, pull its GGUF into Ollama.",
};

export default function models(container, params, opts = {}) {
  const embedded = !!(opts && opts.embedded);
  const isAdmin = api.principal()?.is_admin !== false;
  const undoWindowMs = (opts && opts.undoWindowMs) || UNDO_WINDOW_MS;
  let disposed = false;
  // §17.3092 — the undo outcome panel lives across re-renders (a refusal stays readable after the list reloads).
  const undoMsg = el("div", { class: "model-undo-msg", role: "alert" });
  undoMsg.hidden = true;
  const undoing = new Set();   // change-set ids with an undo in flight (a double click runs once)
  // provider name → string[] of model ids. Populated lazily; null = failed.
  const catalog = new Map();

  async function modelsFor(provider) {
    if (catalog.has(provider)) return catalog.get(provider);
    try {
      const res = await api.get("/models/available", { query: { provider } });
      const list = res.models || [...(res.local || []), ...(res.cloud || [])];
      catalog.set(provider, res.reachable ? list : null);
    } catch {
      catalog.set(provider, null);
    }
    return catalog.get(provider);
  }

  async function load() {
    if (disposed) return;
    mount(container, header(), loading("Loading models & connections…"));
    let roles, conns, history;
    try {
      [roles, conns, history] = await Promise.all([
        api.get("/models/roles"),
        api.get("/models/connections"),
        // §17.3090 — admin only (GET /models/changes is require_admin); a failed history never blanks the page.
        isAdmin
          ? api.get("/models/changes", { query: { limit: HISTORY_LIMIT } }).then((r) => r.changes || [], (e) => ({ error: e }))
          : Promise.resolve(null),
      ]);
    } catch (e) {
      mount(container, header(), errorPanel(e, load));
      return;
    }
    if (disposed) return;
    catalog.clear();
    render(roles.roles || [], conns, history);
  }

  // ── Undo (§17.3090–3093) ───────────────────────────────────────────
  function showUndoOutcome(nodes) {
    if (!nodes) { undoMsg.hidden = true; mount(undoMsg); return; }
    mount(undoMsg, ...nodes);
    undoMsg.hidden = false;
  }

  function showRefusal(ref) {
    const lines = refusalLines(ref);
    if (disposed || !undoMsg.isConnected) { toast(lines.join(" "), "err"); return; }
    const [lead, ...rest] = lines;
    const offBtn = ref.kind === "profile"
      ? el("button", { class: "btn btn-sm", text: "Turn the profile off", "aria-label": "Turn the active model profile off",
                       onClick: () => profileOff(offBtn) })
      : null;
    showUndoOutcome([
      el("p", { text: lead }),
      rest.length ? el("ul", {}, ...rest.map((t) => el("li", { text: t }))) : null,
      offBtn,
    ]);
  }

  async function profileOff(btn) {
    if (!await askConfirm("Every model and setting the profile changed goes back to what it was before it was applied.",
        { title: "Turn the profile off?", confirmText: "Turn it off" })) return;
    if (btn) btn.disabled = true;
    try {
      await api.del("/config/profile");
      showUndoOutcome(null);
      toast("Profile turned off; its models and settings are restored.", "ok");
      if (!disposed) load();
    } catch (e) {
      toast(`Could not turn the profile off: ${e.detail || e.message}`, "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  /** The one undo flow (history row and toast alike): dry run → confirm listing current → restored → undo. */
  async function undoChange(csId, btn) {
    if (!csId || undoing.has(csId)) return;
    undoing.add(csId);
    if (btn) btn.disabled = true;
    try {
      let dry;
      try {
        dry = await api.post("/models/undo", { change_set_id: csId, dry_run: true });
      } catch (e) { showRefusal(undoRefusal(e)); return; }
      const lines = undoPreviewLines(dry);
      const ok = await askConfirm(
        el("div", {},
          el("p", { text: `This restores ${lines.length === 1 ? "this role" : `these ${lines.length} roles`} (now → after the undo):` }),
          el("ul", { class: "model-undo-preview" }, ...lines.map((t) => el("li", { text: t })))),
        { title: "Undo this model change?", confirmText: "Undo it" });
      if (!ok) return;
      let res;
      try {
        res = await api.post("/models/undo", { change_set_id: csId });
      } catch (e) { showRefusal(undoRefusal(e)); return; }
      showUndoOutcome(null);
      const n = Object.keys((res && res.restore) || {}).length;
      offerUndo(`Model change undone — ${n} role${n === 1 ? "" : "s"} restored.`, res && res.change_set && res.change_set.id);
      if (!disposed) load();
    } finally {
      undoing.delete(csId);
      if (btn) btn.disabled = false;
    }
  }

  /** §17.3091 — a write's success toast, offering Undo for `undoWindowMs` when the write recorded a change-set. */
  function offerUndo(msg, csId) {
    if (!isAdmin || !csId) { toast(msg, "ok"); return; }
    toast(msg, "ok", { duration: undoWindowMs,
                       action: { label: "Undo", ariaLabel: `Undo: ${msg}`, onClick: () => undoChange(csId) } });
  }

  function historySection(history) {
    if (!isAdmin) return null;
    let body;
    if (history && history.error) {
      body = el("p", { class: "dim", text: `Could not load the change history: ${history.error.detail || history.error.message}` });
    } else if (!history || !history.length) {
      body = el("p", { class: "dim", text: "No model changes recorded yet." });
    } else {
      body = el("ul", { class: "model-changes", "aria-label": "Recent model changes" }, ...history.map(changeRow));
    }
    return el("div", { class: "models-section" },
      el("h2", { text: "Recent model changes" }),
      el("p", { class: "dim", text: "Who changed which role, and when. Undo puts the roles back as they were — " +
        "only while nothing has changed them since, so a later change is never overwritten." }),
      el("div", { class: "card card-pad" }, undoMsg, body));
  }

  function changeRow(cs) {
    const label = scopeLabel(cs.scope);
    const roles = Object.keys(cs.changes || {}).sort().map(roleToken);
    const undoBtn = cs.undoable
      ? el("button", { class: "btn btn-sm", text: "Undo",
                       "aria-label": `Undo ${label.toLowerCase()} ${shortId(cs.id)} (${roles.join(", ") || "no roles"})` })
      : null;
    if (undoBtn) undoBtn.addEventListener("click", () => undoChange(cs.id, undoBtn));
    return el("li", { class: "model-change", dataset: { changeSet: cs.id } },
      el("div", { class: "model-change-body" },
        el("div", {},
          el("strong", { text: label }),
          el("span", { class: "faint", text: ` · ${cs.actor || "unknown"} · ` }),
          el("span", { class: "faint", text: timeAgo(cs.created_at), title: fmtDate(cs.created_at) })),
        el("ul", { class: "model-change-roles" }, ...changeLines(cs).map((t) => el("li", {}, el("code", { text: t }))))),
      undoBtn || el("span", { class: "faint",
        text: String(cs.scope || "").startsWith("profile") ? "undo by turning the profile off" : "" }));
  }

  function header() {
    if (embedded) return el("p", { class: "dim hub-lede", text: "Connect a backend, then choose which model serves each engine role. Persisted engine-wide; survives a restart. New install? The setup wizard walks you through it." });
    return el(
      "div",
      { class: "view-header" },
      el(
        "div",
        {},
        el("h1", { text: "Models" }),
        el("div", {
          class: "sub",
          text:
            "Connect a backend, then choose which model serves each engine role. " +
            "Everything here is persisted engine-wide and survives a restart.",
        })
      )
    );
  }

  // ── Connections ────────────────────────────────────────────────────
  function connectionCard(c, defaultProvider) {
    const dot = el("span", {
      class: "conn-dot",
      dataset: { state: c.configured ? (c.last_error ? "warn" : "ok") : "off" },
    });
    const status = el("span", {
      class: "faint conn-status",
      text: c.configured
        ? c.last_error
          ? `last test failed: ${String(c.last_error).slice(0, 90)}`
          : c.last_ok_at
            ? "connected"
            : "configured — not tested yet"
        : "not connected",
    });

    const keyInput = el("input", {
      type: "password",
      "aria-label": `API key for ${c.provider}`,
      class: "input input-sm",
      placeholder: c.requires_key
        ? c.api_key === "(set)"
          ? "key stored — type a new one to replace"
          : `paste your key (${c.key_hint})`
        : "no key needed",
      autocomplete: "off",
    });
    if (!c.requires_key) keyInput.disabled = true;

    const urlInput = el("input", {
      class: "input input-sm",
      "aria-label": `Base URL for ${c.provider}`,
      placeholder: c.default_url,
      value: c.base_url === c.default_url ? "" : c.base_url || "",
      title: `default: ${c.default_url}`,
    });

    const saveBtn = el("button", { class: "btn btn-sm btn-primary", text: "Save" });
    const testBtn = el("button", { class: "btn btn-sm", text: "Test" });
    const forgetBtn = el("button", {
      class: "btn btn-ghost btn-sm",
      text: "Forget",
      title: "Delete the stored connection and revert to environment values",
    });

    async function act(btn, fn, busy) {
      const label = btn.textContent;
      btn.disabled = true;
      btn.textContent = busy;
      try {
        await fn();
      } catch (e) {
        toast(`${c.provider}: ${e.detail || e.message}`, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = label;
      }
    }

    saveBtn.addEventListener("click", () =>
      act(saveBtn, async () => {
        const body = {};   // §17.2560 — a Save keeps the provider's on/off switch
        // Omit api_key entirely when untouched so the server keeps the stored
        // one (the field is a password input; echoing it back would be worse).
        if (c.requires_key && keyInput.value) body.api_key = keyInput.value;
        if (urlInput.value.trim()) body.base_url = urlInput.value.trim();
        await api.req(`/models/connections/${c.provider}`, { method: "PUT", body });
        keyInput.value = "";
        toast(`${c.provider} saved.`, "ok");
        load();
      }, "Saving…")
    );

    testBtn.addEventListener("click", () =>
      act(testBtn, async () => {
        status.textContent = "testing…";
        const res = await api.post(`/models/connections/${c.provider}/test`, {});
        dot.dataset.state = res.ok ? "ok" : "err";
        status.textContent = res.detail || (res.ok ? "connected" : "failed");
        if (res.ok) catalog.set(c.provider, res.models || []);
      }, "Testing…")
    );

    forgetBtn.addEventListener("click", () =>
      act(forgetBtn, async () => {
        if (!await askConfirm(`The stored credentials for ${c.provider} are removed from this engine.`,
            { title: `Forget the ${c.provider} connection?`, confirmText: "Forget it", danger: true })) return;
        await api.del(`/models/connections/${c.provider}`);
        toast(`${c.provider} connection removed.`, "ok");
        load();
      }, "…")
    );

    return el(
      "div",
      { class: "card card-pad conn-card" },
      el(
        "div",
        { class: "row row-wrap conn-head" },
        dot,
        el("strong", { text: c.label }),
        c.provider === defaultProvider
          ? el("span", { class: "badge ok", text: "default" })
          : null,
        el("span", { class: "spacer" }),
        status
      ),
      // A stored key we can no longer decrypt is actionable, not cosmetic.
      c.key_unreadable
        ? el("div", {
            class: "conn-warn",
            text:
              "⚠ The stored key can't be decrypted (the encryption secret changed). " +
              "Enter it again to restore this connection.",
          })
        : null,
      isAdmin
        ? el(
            "div",
            { class: "conn-fields" },
            el("label", { class: "conn-label", text: "API key" }),
            keyInput,
            el("label", { class: "conn-label", text: "Endpoint" }),
            urlInput
          )
        : null,
      el("div", { class: "faint conn-help", text: PROVIDER_HELP[c.provider] || "" }),
      isAdmin
        ? el("div", { class: "row conn-actions" }, saveBtn, testBtn,
            c.key_source === "db" ? forgetBtn : null)
        : null
    );
  }

  function connectionsSection(conns) {
    const defSel = el("select", { class: "input input-sm", "aria-label": "Default provider" },
      ...conns.providers.map((p) =>
        el("option", { value: p, text: p, selected: p === conns.default_provider ? "" : null })));
    defSel.value = conns.default_provider;
    defSel.addEventListener("change", async () => {
      try {
        await api.req("/models/default-provider", {
          method: "PUT", body: { provider: defSel.value },
        });
        toast(`Default backend → ${defSel.value}`, "ok");
        load();
      } catch (e) {
        toast(`${e.detail || e.message}`, "err");
        defSel.value = conns.default_provider;
      }
    });

    return el(
      "div",
      { class: "models-section" },
      el(
        "div",
        { class: "row row-wrap section-head" },
        el("h2", { text: "Connections" }),
        el("span", { class: "spacer" }),
        isAdmin
          ? el("label", { class: "row faint default-provider" },
              "Default backend ", defSel)
          : null
      ),
      el("p", {
        class: "dim",
        text:
          "Any role with no backend of its own uses the default. Keys are " +
          "encrypted before they are stored and are never shown again.",
      }),
      el("div", { class: "grid grid-2 conn-grid" },
        ...conns.connections.map((c) => connectionCard(c, conns.default_provider)))
    );
  }

  // ── Roles ──────────────────────────────────────────────────────────
  function render(roles, conns, history) {
    if (disposed) return;
    mount(
      container,
      header(),
      connectionsSection(conns),
      el(
        "div",
        { class: "models-section" },
        el("h2", { text: "Roles" }),
        el("p", {
          class: "dim",
          text:
            "Each role can run on a different backend — keep cheap local models " +
            "for triage and routing, and put the heavy reasoning roles on a " +
            "hosted model.",
        }),
        el(
          "div",
          { class: "card card-pad" },
          el(
            "table",
            { class: "table models-table" },
            el(
              "thead",
              {},
              el(
                "tr",
                {},
                el("th", { text: "Role" }),
                el("th", { text: "Backend" }),
                el("th", { text: "Model" }),
                el("th", { text: "Source" }),
                el("th", { text: isAdmin ? "Actions" : "" })
              )
            ),
            el("tbody", {}, ...roles.map((r) => roleRow(r, conns)))
          ),
          el("div", {
            class: "faint",
            text:
              "Locked roles (embedder, reranker) are config-only: the embedding " +
              "dim is probed at startup and the reranker is a process singleton — " +
              "set their env vars and restart to change them.",
          })
        )
      ),
      historySection(history)
    );
  }

  function roleRow(r, conns) {
    const token = r.role === "model_embedder_pipeline" ? "embedder" : r.role.replace("model_", "");
    const status = el("span", { class: "faint models-row-status" });

    if (!isAdmin || !r.switchable) {
      return el(
        "tr",
        {},
        el("td", {}, el("code", { text: token }),
          r.switchable ? null : el("span", { class: "faint", text: " 🔒" })),
        el("td", {}, el("span", { class: "badge", text: r.provider })),
        el("td", {}, el("code", { text: r.model }), status),
        el("td", {}, sourceBadge(r.source)),
        el("td", {})
      );
    }

    // Backend picker. Changing it re-scopes the model list below, so an
    // operator never types a model name into the wrong backend.
    const provSel = el("select", { class: "input input-sm models-provider", "aria-label": `Backend for ${r.role}` },
      ...conns.providers.map((p) => el("option", { value: p, text: p })));
    provSel.value = r.provider;

    // A datalist keeps this a free-text field (so an unlisted model is still
    // settable) while offering the backend's real catalog.
    const listId = `models-${r.role}`;
    const datalist = el("datalist", { id: listId });
    const input = el("input", {
      class: "input input-sm models-input",
      "aria-label": `Model for ${r.role}`,
      // Not the current value echoed back (reads as a filled field) — an
      // explicit change affordance. The env default stays on the tooltip.
      placeholder: "change model…",
      title: `env default: ${r.env_default}`,
      list: listId,
    });

    async function fillCatalog() {
      const list = await modelsFor(provSel.value);
      if (disposed) return;
      mount(datalist, ...(list || []).map((m) => el("option", { value: m })));
      input.placeholder = list === null
        ? `${provSel.value} not connected`
        : list.length ? "change model…" : "no models listed";
    }
    provSel.addEventListener("change", fillCatalog);
    fillCatalog();

    const setBtn = el("button", { class: "btn btn-sm", text: "Set" });
    const resetBtn = el("button", {
      class: "btn btn-ghost btn-sm",
      text: "Reset",
      title: `Revert to env default (${r.env_default})`,
    });
    const probeBtn = el("button", { class: "btn btn-ghost btn-sm", text: "Probe" });

    async function act(btn, fn, busyLabel) {
      const label = btn.textContent;
      btn.disabled = true;
      btn.textContent = busyLabel;
      try {
        await fn();
      } catch (e) {
        toast(`${token}: ${e.detail || e.message}`, "err");
      } finally {
        btn.disabled = false;
        btn.textContent = label;
      }
    }

    setBtn.addEventListener("click", () =>
      act(setBtn, async () => {
        const model = input.value.trim();
        if (!model) {
          toast("Enter or pick a model first.", "err");
          return;
        }
        const res = await api.req(`/models/roles/${r.role}`, {
          method: "PUT", body: { model, provider: provSel.value },
        });
        offerUndo(`${token} → ${provSel.value}/${model} (persisted engine-wide)`, res && res.change_set_id);
        load();
      }, "Setting…")
    );

    resetBtn.addEventListener("click", () =>
      act(resetBtn, async () => {
        const res = await api.del(`/models/roles/${r.role}`);
        offerUndo(`${token} reverted to env default`, res && res.change_set_id);
        load();
      }, "Resetting…")
    );

    // The generate-probe is an Ollama path (it hits /api/generate directly to
    // dodge model_router's fallback). For a remote backend the equivalent
    // check is the connection Test button, so say so rather than 404-ing.
    probeBtn.addEventListener("click", () =>
      act(probeBtn, async () => {
        if (provSel.value !== "ollama") {
          status.textContent = " — use Test on the backend's card above";
          return;
        }
        const model = input.value.trim() || r.model;
        status.textContent = ` probing ${model}…`;
        const res = await api.post("/models/probe", { model });
        status.textContent = res.ok
          ? ` ✓ ${model} live (${res.latency_ms} ms)`
          : ` ✗ ${model}: ${String(res.error || "").slice(0, 120)}`;
      }, "Probing…")
    );

    return el(
      "tr",
      {},
      el("td", {}, el("code", { text: token })),
      el("td", {}, provSel),
      el("td", {}, el("code", { text: r.model }), status),
      el("td", {}, sourceBadge(r.source)),
      el("td", {}, el("div", { class: "row models-actions" }, input, datalist, setBtn, resetBtn, probeBtn))
    );
  }

  load();
  return () => {
    disposed = true;
  };
}
