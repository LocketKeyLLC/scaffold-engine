// Reusable UI components shared across views.
import { el, errText, errWithHint, copy as copyText } from "./util.js";
import * as api from "./api.js";
import { filterRenderable, actionLabel, actionTarget } from "./next_actions.js";
import { statusLabel } from "./vocab.js";

/**
 * §17.854 (audit G6) — make a non-button element behave like a button for
 * KEYBOARD users. Click-only handlers on <tr>/<div> tiles left the app's
 * carefully-defined :focus-visible rings as dead code and the elements
 * unreachable without a mouse. Adds tabindex + role + Enter/Space activation.
 * `role` defaults to "button"; pass "link" for row-navigations.
 */
export function makeClickable(node, handler, { role = "button", label } = {}) {
  node.setAttribute("tabindex", "0");
  node.setAttribute("role", role);
  if (label) node.setAttribute("aria-label", label);
  node.addEventListener("click", handler);
  node.addEventListener("keydown", (e) => {
    // §17.2758 (review-1212 clients3-9) — only a key pressed ON the row activates it. A keydown that
    // bubbled from a link or button inside the row (Home's "Continue →", the next-action chips) is
    // that control's own activation; cancelling it here made those controls dead to the keyboard.
    if (e.target !== node) return;
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      handler(e);
    }
  });
  return node;
}

/** Status pill. Adds `st-<status>` for the color mapping in app.css; the
 *  words come from the operator vocabulary (vocab.js), never the raw enum
 *  (`assisted_running` read as "assisted running" on every surface). The
 *  enum stays on the title for anyone who needs it. */
export function statusBadge(status) {
  const s = status || "unknown";
  return el("span", { class: `badge st-${s}`, text: statusLabel(s), title: s });
}

/** A labelled stat tile. `opts.accent` sets a color class; `opts.onClick` makes it clickable. */
export function statTile(label, value, opts = {}) {
  const val = el("div", { class: "stat-val", text: String(value) });
  if (opts.accent) val.classList.add(`accent-${opts.accent}`);
  const tile = el(
    "div",
    {
      class: "card stat" + (opts.onClick ? " clickable" : ""),
      title: opts.title || "",
    },
    val,
    el("div", { class: "stat-label", text: label })
  );
  // §17.854 (audit G6) — keyboard-activatable when clickable.
  if (opts.onClick) makeClickable(tile, opts.onClick, { label });
  return tile;
}

/** Centered loading spinner block. */
export function loading(text = "Loading…") {
  return el("div", { class: "loading-block" }, el("span", { class: "spin" }), el("span", { class: "dim", text }));
}

/** Error panel. */
export function errorPanel(err, retry) {
  const detail = errText(err);  // §17.2185 — never "[object Object]"
  const status = err?.status ? ` (HTTP ${err.status})` : "";
  return el(
    "div",
    { class: "card empty-state" },
    el("div", { class: "empty-icon", text: "⚠️" }),
    el("p", { text: `${detail}${status}` }),
    retry ? el("button", { class: "btn btn-sm", text: "Retry", onClick: retry }) : null
  );
}

/**
 * Full-card empty state with an optional call-to-action.
 * opts: { icon, title, body, small, action }.
 * action: { label, href?, onClick?, primary?, newTab? } — an <a> when href is
 * given (a CTA to e.g. #/new), otherwise a <button>. Defaults to primary.
 */
export function emptyState({ icon, title, body, small = false, action } = {}) {
  const kids = [];
  if (icon) kids.push(el("div", { class: "empty-icon", text: icon }));
  if (title) kids.push(el("div", { class: "empty-title", text: title }));
  if (body) kids.push(el("p", { class: "empty-body", text: body }));
  if (action) {
    const cls = "btn " + (action.primary === false ? "btn-ghost" : "btn-primary");
    kids.push(
      action.href
        ? el("a", {
            class: cls,
            href: action.href,
            text: action.label,
            ...(action.newTab ? { target: "_blank", rel: "noopener" } : {}),
          })
        : el("button", { class: cls, text: action.label, onClick: action.onClick })
    );
  }
  return el("div", { class: "card empty-state" + (small ? " small" : "") }, ...kids);
}

const TOAST_ICON = { err: "⚠", ok: "✓", "": "ℹ" };
const TOAST_MAX = 4; // cap the stack so a burst can't cover the screen
let toastHost = null;

/**
 * Transient notification. `kind`: "" (info) | "ok" | "err".
 * `opts.duration` ms overrides the default TTL (errors persist longer);
 * pass 0 to require manual dismissal. Returns a dismiss() fn.
 * Each toast is its own live region (role=alert for errors → assertive,
 * role=status otherwise → polite) so screen readers announce it on insert.
 */
/** §17.2719 (review-1212 clients3-18) — save a <select>'s new value; on failure put back the last value
 *  the server confirmed (`confirmed()`; null = leave it) so the page never claims a setting it does not hold.
 *  `post(value)` returns the new state; `show(state)` renders it (and records the new confirmed value). */
export async function saveSelect(sel, confirmed, post, show, { toastFn } = {}) {
  const say = toastFn || toast;
  try {
    show(await post(sel.value));
    say("Saved.", "ok");
    return true;
  } catch (e) {
    const prev = confirmed();
    if (prev != null) sel.value = prev;
    say(`Could not change it: ${errWithHint(e)}`, "err");
    return false;
  }
}

export function toast(msg, kind = "", opts = {}) {
  if (!toastHost) {
    toastHost = el("div", { class: "toast-host" });
    document.body.append(toastHost);
  }
  while (toastHost.children.length >= TOAST_MAX) toastHost.firstChild.remove();

  // §17.3091 — an optional action ({label, onClick, ariaLabel}), e.g. "Undo", offered for as long as the toast is
  // up: one click dismisses the toast and runs it once. Its accessible name says what it acts on.
  const act = opts.action && opts.action.label ? opts.action : null;
  let dismissed = false;
  const dismiss = () => {
    if (dismissed) return;
    dismissed = true;
    t.classList.add("leaving");
    setTimeout(() => t.remove(), 220);
  };
  const t = el(
    "div",
    { class: `toast ${kind}`.trim(), role: kind === "err" ? "alert" : "status" },
    el("span", { class: "toast-ico", "aria-hidden": "true", text: TOAST_ICON[kind] ?? TOAST_ICON[""] }),
    el("span", { class: "toast-msg", text: msg }),
    act ? el("button", {
      class: "toast-act", text: act.label, "aria-label": act.ariaLabel || act.label,
      onClick: () => { if (dismissed) return; dismiss(); act.onClick(); },
    }) : null,
    el("button", { class: "toast-x", text: "✕", title: "Dismiss", "aria-label": "Dismiss", onClick: dismiss })
  );
  toastHost.append(t);

  // §17.846 — errors are STICKY: they stay until the operator dismisses them.
  // A 6s auto-dismiss let a mid-approve failure vanish before it could be
  // read ("received an error that disappeared"). Success/info stay timed;
  // an explicit opts.duration still wins for callers that know better.
  const ttl = opts.duration ?? (kind === "err" ? 0 : 3200);
  if (ttl > 0) setTimeout(dismiss, ttl);
  return dismiss;
}

/** §17.1134 (ledger D-6) — render a job's `next_actions` as chips: navigation
 *  to the hub tab where the verb lives, or the id-in-path call the registry
 *  spells out (destructive ones confirm first). Noise ("wait") is filtered. */
export function nextActionChips(actions, { jobId, limit = 3, onDone, kinds = null, omit = null, here } = {}) {
  // `kinds`: restrict to ["call"] where a row already has its own navigation
  // button (Home) — a "Next step" chip beside "Continue →" is the same door twice.
  // `omit`: action names the surface already offers (the Run tab's flow guide
  // carries "Read the output", so its "View output" chip was the same door).
  // §17.2725 (review-1212 clients3-19) — `here`: the page the chips render on. A nav chip to it is a
  // dead button (an equal hash fires no hashchange): Retry/Skip/Decide on the Run tab linked to the
  // Run tab. Those are dropped; the surface's own cards carry those verbs.
  const at = here !== undefined ? here : (typeof location !== "undefined" ? location.hash : "");
  const list = filterRenderable(actions)
    .filter((a) => !kinds || kinds.includes(actionTarget(a, jobId).kind))
    .filter((a) => !omit || !omit.includes(a.action))
    .filter((a) => !isSelfLink(actionTarget(a, jobId), at))
    .slice(0, limit);
  if (!list.length) return null;
  return el("div", { class: "row row-wrap next-actions" }, ...list.map((a) => {
    const t = actionTarget(a, jobId);
    const label = actionLabel(a);
    if (t.kind === "nav") return el("a", { class: "btn btn-sm btn-ghost next-action", href: t.href, text: label, title: a.description || "" });
    return el("button", {
      class: "btn btn-sm btn-ghost next-action", text: label, title: a.description || "",
      onClick: async (ev) => {
        ev.preventDefault();
        // §17.1180 (audit U6) — these are the destructive next-actions
        // ("Delete this job and everything under it?", "Abandon this assist
        // session?"), so this is the confirmation that most needs to be a real
        // dialog. `askConfirm` is a hoisted function declaration below.
        if (t.confirm && !await askConfirm(t.confirm, {
          title: "Are you sure?", confirmText: label, danger: true,
        })) return;
        try { await api.req(t.endpoint, { method: t.method }); toast(`${label}: done`, "ok"); onDone?.(); }
        catch (e) { toast(String(e?.message || e), "err"); }
      },
    });
  }));
}

/** Pure (§17.2725): is this chip target a navigation to the page it is on? */
export function isSelfLink(target, here) {
  if (!target || target.kind !== "nav" || !here) return false;
  const norm = (h) => String(h || "").replace(/^#/, "").replace(/\/+$/, "");
  return norm(target.href) === norm(here);
}

/** Extract an assist session id from a job's next_actions (endpoint /assist/<id>/...). */
export function assistSessionFromActions(actions) {
  for (const a of actions || []) {
    const m = /\/assist\/([0-9a-f-]{36})/i.exec(a.endpoint || a.command || "");
    if (m) return m[1];
  }
  return null;
}

/** A small link-styled button for row/card actions. */
export function actionLink(label, href, opts = {}) {
  return el("a", {
    class: "btn btn-sm" + (opts.primary ? " btn-primary" : " btn-ghost"),
    href,
    text: label,
    ...(opts.title ? { title: opts.title } : {}),
  });
}

// §17.1118 (Phase 1 ledger U-11) — focus management for anything that pops
// over the page. The replan modal and the plan drawer had no dialog role, no
// focus move, no Tab trap, no Escape, and no return-focus. This is the one
// helper both use: it marks the element as a dialog, moves focus to its first
// focusable, keeps Tab inside (modal) or just handles Escape (non-modal), and
// hands focus back to wherever it came from on close.
const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function focusables(root) {
  return root ? Array.from(root.querySelectorAll(FOCUSABLE)).filter((n) => !n.hidden && n.offsetParent !== null || n === document.activeElement) : [];
}

/** Pure: the index Tab (or Shift+Tab) lands on inside a trap of `count` items. */
export function nextFocusIndex(current, count, backwards) {
  if (count <= 0) return -1;
  if (current < 0) return backwards ? count - 1 : 0;
  return backwards ? (current - 1 + count) % count : (current + 1) % count;
}

export function openDialog(node, { label, onClose, trap = true, initialFocus } = {}) {
  const opener = typeof document !== "undefined" ? document.activeElement : null;
  node.setAttribute("role", "dialog");
  if (trap) node.setAttribute("aria-modal", "true");
  if (label) node.setAttribute("aria-label", label);
  if (!node.hasAttribute("tabindex")) node.setAttribute("tabindex", "-1");
  const onKey = (e) => {
    if (e.key === "Escape") { e.preventDefault(); if (onClose) onClose(); return; }
    if (trap && e.key === "Tab") {
      const items = focusables(node);
      if (!items.length) { e.preventDefault(); node.focus(); return; }
      const i = items.indexOf(document.activeElement);
      const next = items[nextFocusIndex(i, items.length, e.shiftKey)];
      if (i === -1 || (e.shiftKey && i === 0) || (!e.shiftKey && i === items.length - 1)) { e.preventDefault(); next.focus(); }
    }
  };
  node.addEventListener("keydown", onKey);
  const first = initialFocus || focusables(node)[0] || node;
  try { first.focus(); } catch (e) { console.debug("openDialog: initial focus failed", e); }
  let closed = false;
  return {
    close() {
      if (closed) return;
      closed = true;
      node.removeEventListener("keydown", onKey);
      if (opener && typeof opener.focus === "function" && document.contains(opener)) {
        try { opener.focus(); } catch (e) { console.debug("openDialog: focus restore failed", e); }
      }
    },
  };
}



// §17.1180 (audit U6) — an accessible replacement for native `confirm()` and
// `prompt()`.
//
// Two views reached for the browser's own dialogs while importing this
// module's `openDialog` a few lines above: `approvals.js::reject()` used
// `confirm()`, and assist's "↶ Restore a reopened step" used `prompt()` to ask
// the operator to RECALL AND TYPE a step key the engine already knows. Native
// dialogs take focus out of the SPA, cannot be styled or themed, are blocked
// outright in some embedded contexts, and — for the prompt — put the burden of
// remembering an identifier on the person instead of the machine.
//
// `askConfirm` resolves true/false. `askChoice` resolves the chosen value or
// null. Both are real dialogs: role, focus moved in, Tab trapped, Escape
// cancels, focus returned to the opener — the §17.1118 contract `openDialog`
// already implements.
// §17.2733 (review-1212 clients3-21) — every open ask* dialog, so a view change can cancel them: a
// confirm left open across Back used to sit over the next view with its focus trap, and answering it
// acted for a page no longer on screen.
const _openShells = new Set();

/** Cancel every open askConfirm/askChoice/askText (each resolves as if Cancel was pressed). */
export function cancelOpenDialogs() {
  for (const s of [..._openShells]) s.cancel();
}

function _modalShell(title, body, actions, label) {
  const card = el("div", { class: "modal-card" },
    el("h3", { class: "modal-title", text: title }),
    body,
    el("div", { class: "modal-actions" }, ...actions));
  const overlay = el("div", { class: "modal-overlay" }, card);
  document.body.append(overlay);
  let dialog = null;
  const entry = { cancel: () => close() };
  _openShells.add(entry);
  const close = () => {
    _openShells.delete(entry);
    if (dialog) dialog.close();
    overlay.remove();
  };
  return { overlay, card, close, arm(onCancel, { initialFocus } = {}) {
    entry.cancel = onCancel;
    overlay.addEventListener("click", (ev) => { if (ev.target === overlay) onCancel(); });
    dialog = openDialog(card, { label: label || title, onClose: onCancel, initialFocus });
  } };
}

export function askConfirm(message, { title = "Are you sure?", confirmText = "Confirm",
                                      cancelText = "Cancel", danger = false } = {}) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { if (done) return; done = true; shell.close(); resolve(v); };
    const ok = el("button", {
      class: "btn btn-sm " + (danger ? "btn-danger" : "btn-primary"),
      text: confirmText, onClick: () => finish(true),
    });
    const no = el("button", { class: "btn btn-sm btn-ghost", text: cancelText,
                              onClick: () => finish(false) });
    // §17.3091 — a message may be a node (a confirm that lists what it will change, e.g. a model undo's
    // role-by-role preview); a string stays one paragraph.
    const body = typeof message === "string" ? el("p", { class: "modal-body", text: message })
                                             : el("div", { class: "modal-body" }, message);
    const shell = _modalShell(title, body, [ok, el("span", { class: "spacer" }), no], title);
    // §17.2759 (review-1212 clients3-28) — a destructive confirm opens on Cancel (WAI-ARIA APG
    // alertdialog: focus the least destructive action), so a reflexive Enter never stops or deletes.
    shell.arm(() => finish(false), { initialFocus: danger ? no : undefined });
  });
}

export function askChoice(message, options, { title = "Choose one", cancelText = "Cancel",
                                              empty = "Nothing to choose." } = {}) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { if (done) return; done = true; shell.close(); resolve(v); };
    const list = (options || []).map((o) =>
      el("button", {
        class: "btn btn-sm btn-ghost modal-choice",
        text: o.label,
        title: o.hint || "",
        onClick: () => finish(o.value),
      }));
    const body = el("div", { class: "modal-body" },
      el("p", { text: message }),
      list.length ? el("div", { class: "modal-choices" }, ...list)
                  : el("p", { class: "dim", text: empty }));
    const no = el("button", { class: "btn btn-sm btn-ghost", text: cancelText,
                              onClick: () => finish(null) });
    const shell = _modalShell(title, body, [el("span", { class: "spacer" }), no], title);
    shell.arm(() => finish(null));
  });
}

// §17.3141 — a small form in a dialog (the Access tabs' "New key", "Edit role", "Quota override"), the same
// §17.1118 contract as askConfirm: role=dialog, focus on the first field, Tab kept inside, Escape cancels, focus
// back to the opener, cancelled by a view change. Every control has a <label for> (ids are unique per dialog).
// `fields`: [{ name, label, type: "text"|"number"|"select"|"checkbox", value, options: [[value, label]],
// placeholder, hint, required }]. `validate(values)` returns an error to show (the dialog stays open) or null.
// Resolves the values ({name: string|boolean}) or null on Cancel / Escape.
let _formSeq = 0;
export function askForm(title, fields, { message = "", confirmText = "Save", cancelText = "Cancel",
                                         validate = null } = {}) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { if (done) return; done = true; shell.close(); resolve(v); };
    const seq = ++_formSeq;
    const controls = {};
    const rows = (fields || []).map((f) => {
      const fid = `askf-${seq}-${f.name}`;
      const hintId = f.hint ? `${fid}-hint` : null;
      let node;
      if (f.type === "select") {
        node = el("select", { class: "input", id: fid, "aria-describedby": hintId },
          ...(f.options || []).map(([v, l]) => el("option", { value: v, text: l })));
        node.value = f.value ?? (f.options && f.options[0] ? f.options[0][0] : "");
      } else if (f.type === "checkbox") {
        node = el("input", { type: "checkbox", id: fid, "aria-describedby": hintId });
        node.checked = !!f.value;
      } else {
        node = el("input", { class: "input", id: fid, type: f.type === "number" ? "number" : "text",
                             placeholder: f.placeholder || "", "aria-describedby": hintId,
                             required: !!f.required, step: f.type === "number" ? "any" : null,
                             min: f.type === "number" ? "0" : null, autocomplete: "off" });
        node.value = f.value == null ? "" : String(f.value);
        node.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } });
      }
      controls[f.name] = { node, f };
      const label = el("label", { for: fid, text: f.label });
      return el("div", { class: "form-field" + (f.type === "checkbox" ? " form-check" : "") },
        f.type === "checkbox" ? [node, label] : [label, node],
        f.hint ? el("div", { class: "dim small", id: hintId, text: f.hint }) : null);
    });
    const error = el("p", { class: "form-error", role: "alert", hidden: true });
    const values = () => Object.fromEntries(Object.entries(controls).map(([k, { node, f }]) =>
      [k, f.type === "checkbox" ? !!node.checked : String(node.value ?? "")]));
    function submit() {
      const v = values();
      const missing = (fields || []).find((f) => f.required && !String(v[f.name] ?? "").trim());
      const why = missing ? `${missing.label} is required.` : (validate ? validate(v) : null);
      if (why) {
        error.textContent = why;
        error.hidden = false;
        try { (missing ? controls[missing.name].node : error).focus(); } catch (e) { console.debug("askForm: focus failed", e); }
        return;
      }
      finish(v);
    }
    const ok = el("button", { class: "btn btn-sm btn-primary", type: "button", text: confirmText, onClick: submit });
    const no = el("button", { class: "btn btn-sm btn-ghost", type: "button", text: cancelText, onClick: () => finish(null) });
    const body = el("div", { class: "modal-body" }, message ? el("p", { text: message }) : null, ...rows, error);
    const shell = _modalShell(title, body, [ok, el("span", { class: "spacer" }), no], title);
    const first = Object.values(controls)[0];
    shell.arm(() => finish(null), { initialFocus: first ? first.node : undefined });
  });
}

// §17.3141 — show a secret ONCE (a freshly minted API key): a read-only box, a Copy button and the plain warning
// that it will not be shown again. Nothing keeps the value: the box is emptied when the dialog closes, and the
// caller drops its own reference. Resolves when closed ("I've stored it", Escape).
export function showSecretOnce(secret, { title = "Copy the new key now", label = "New key",
                                         message = "", copyFn = null } = {}) {
  return new Promise((resolve) => {
    let done = false;
    const box = el("input", { class: "input modal-input mono", type: "text", readonly: true, "aria-label": label,
                              autocomplete: "off", spellcheck: "false" });
    box.value = secret;
    const finish = () => { if (done) return; done = true; box.value = ""; shell.close(); resolve(); };
    const copyBtn = el("button", { class: "btn btn-sm", type: "button", text: "Copy",
                                   "aria-label": `Copy the ${label.toLowerCase()} to the clipboard` });
    copyBtn.addEventListener("click", async () => {
      const okCopy = await (copyFn || copyText)(box.value);
      copyBtn.textContent = okCopy ? "Copied" : "Copy failed — select the text and copy it";
    });
    const doneBtn = el("button", { class: "btn btn-sm btn-primary", type: "button", text: "I've stored it",
                                   onClick: finish });
    const body = el("div", { class: "modal-body" },
      message ? el("p", { text: message }) : null,
      el("p", { class: "secret-once-warn", role: "note",
                text: "This is the only time it is shown. You won't see it again — copy it now and keep it somewhere safe." }),
      el("div", { class: "row" }, box, copyBtn));
    const shell = _modalShell(title, body, [doneBtn], title);
    shell.arm(finish, { initialFocus: copyBtn });
  });
}

// §17.2199 — one line of free text, the accessible way (never `window.prompt`): resolves the trimmed text,
// or null on Cancel / Escape / an empty box. Enter submits. The same §17.1118 dialog contract as askConfirm;
// focus lands in the box.
export function askText(message, { title = "Type a line", placeholder = "", confirmText = "OK",
                                   cancelText = "Cancel", allowEmpty = false } = {}) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (v) => { if (done) return; done = true; shell.close(); resolve(v); };
    const input = el("input", { class: "input modal-input", type: "text", placeholder, "aria-label": title });
    // §17.2204 — allowEmpty: an empty submit is "" (a deliberate blank), Cancel is still null.
    const submit = () => finish(input.value.trim() || (allowEmpty ? "" : null));
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } });
    const ok = el("button", { class: "btn btn-sm btn-primary", text: confirmText, onClick: submit });
    const no = el("button", { class: "btn btn-sm btn-ghost", text: cancelText, onClick: () => finish(null) });
    const shell = _modalShell(title, el("div", { class: "modal-body" }, el("p", { text: message }), input),
                              [ok, el("span", { class: "spacer" }), no], title);
    shell.arm(() => finish(null));
    try { input.focus(); } catch (e) { console.debug("askText: focus failed", e); }
  });
}
