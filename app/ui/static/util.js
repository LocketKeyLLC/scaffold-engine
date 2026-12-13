// Shared DOM + formatting helpers. Zero dependencies.

/** Create an element. `attrs` may include: class, text, html, on{Event}, dataset, and any attribute. children may be nodes/strings. */
export function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k === "html") node.innerHTML = v;
    else if (k === "dataset") Object.assign(node.dataset, v);
    else if (k.startsWith("on") && typeof v === "function") {
      node.addEventListener(k.slice(2).toLowerCase(), v);
    } else if (v === true) node.setAttribute(k, "");
    else node.setAttribute(k, v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    node.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  return node;
}

/** Replace all children of `parent` with `nodes`. */
export function mount(parent, ...nodes) {
  parent.replaceChildren(...nodes.flat().filter((n) => n != null));
  return parent;
}

/** §17.2760 (review-1212 clients3-10) — `mount`, but keyboard focus survives the re-render.
 *  A poll or stream that rebuilds a list (Home every 10 s, the theater's node list on every event,
 *  Preferences on every toggle) used to drop focus to <body> mid-Tab. Rows carry `data-key`; when
 *  focus was inside `parent`, the new node with the same key (or the same-index control of the same
 *  tag inside it) gets focus back. Nothing moves when focus was elsewhere. */
export function remountKeepingFocus(parent, ...nodes) {
  const doc = typeof document !== "undefined" ? document : null;
  const active = doc ? doc.activeElement : null;
  let key = null, tag = "", idx = -1;
  if (active && active !== parent && parent.contains && parent.contains(active)) {
    let n = active;
    while (n && n !== parent && !(n.getAttribute && n.getAttribute("data-key") != null)) n = n.parentNode;
    if (n && n !== parent) {
      key = n.getAttribute("data-key");
      if (n !== active) {
        tag = String(active.tagName || "").toLowerCase();
        idx = Array.from(n.querySelectorAll(tag)).indexOf(active);
      }
    }
  }
  mount(parent, ...nodes);
  if (key == null) return parent;
  const keyed = Array.from(parent.querySelectorAll("[data-key]")).find((n) => n.getAttribute("data-key") === key);
  if (!keyed) return parent;
  const target = idx >= 0 ? Array.from(keyed.querySelectorAll(tag))[idx] : keyed;
  try { (target || keyed).focus({ preventScroll: true }); } catch (e) { console.debug("remountKeepingFocus: focus failed", e); }
  return parent;
}

/** §17.2764 (review-1212 clients3-15) — "the last request wins". Each begin() aborts the previous
 *  request (pass `signal` to the api call) and returns `current()`, true only while no newer begin()
 *  or abort() has happened — check it before rendering, so an older answer that arrives late never
 *  shows under a newer query. abort() cancels the in-flight one (a view's dispose). */
export function latestRequest() {
  let ctl = null;
  let seq = 0;
  return {
    begin() {
      if (ctl) ctl.abort();
      ctl = new AbortController();
      const mine = ++seq;
      return { signal: ctl.signal, current: () => mine === seq };
    },
    abort() {
      if (ctl) ctl.abort();
      ctl = null;
      seq += 1;
    },
  };
}

export function clear(node) {
  node.replaceChildren();
  return node;
}

/** A short 8-char id prefix for display. */
export function shortId(id) {
  return id ? String(id).slice(0, 8) : "—";
}

/** Relative time, e.g. "3m ago". Accepts ISO string or Date. */
export function timeAgo(ts) {
  if (!ts) return "—";
  const then = new Date(ts).getTime();
  if (Number.isNaN(then)) return "—";
  const s = Math.round((Date.now() - then) / 1000);
  if (s < 0) return "just now";
  if (s < 60) return `${s}s ago`;
  const m = Math.round(s / 60);
  if (m < 60) return `${m}m ago`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h}h ago`;
  const d = Math.round(h / 24);
  return `${d}d ago`;
}

export function fmtDate(ts) {
  if (!ts) return "—";
  const d = new Date(ts);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString();
}

export function fmtNum(n) {
  if (n == null) return "—";
  return Number(n).toLocaleString();
}

export function fmtUsd(n) {
  if (n == null) return "—";
  const v = Number(n);
  return v < 0.01 && v > 0 ? `$${v.toFixed(4)}` : `$${v.toFixed(2)}`;
}

/** Debounce a function. */
export function debounce(fn, ms = 250) {
  let t;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}

/** Minimal, safe markdown → HTML for read-only display (headings, bold, code,
 *  lists, links, paragraphs). Escapes HTML first so it's injection-safe.
 *
 *  §17.814 (audit C3) — fenced blocks are stashed behind a NUL-delimited
 *  sentinel (\x00MD<i>\x00), NOT a bare " <i> ": the old restore pass ran
 *  / (\d+) / over ALL text, so any space-delimited integer in ordinary prose
 *  was treated as a stash index ("Phase 1 refines... in 3 minutes" became
 *  "Phaseundefinedrefines..."). NUL can't be typed in real content, survives
 *  the HTML escape untouched, and the restore matches ONLY exact sentinels. */
export function mdToHtml(src) {
  if (!src) return "";
  // §17.854 — quotes MUST be escaped: the link rule below interpolates the
  // captured URL into href="...", so an unescaped `"` in LLM-emitted text lets
  // a crafted link inject attributes (e.g. override rel="noopener").
  const esc = (s) =>
    s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  // fenced code blocks — stashed on their own paragraph so the wrapper below
  // never buries a <pre> inside a <p>.
  const blocks = [];
  // §17.847 — the fence info string (```bash) is metadata, NOT code: it used
  // to land inside the block, so copy-pasting a walkthrough command grabbed
  // "bash" as line 1 ("achieves nothing" — operator). Strip it, keep it as a
  // label, and give every block a copy button (delegated handler in app.js —
  // strict CSP forbids inline handlers).
  let text = String(src).replace(/```([^\n]*)\n?([\s\S]*?)```/g, (_, info, code) => {
    const lang = esc(info.trim().split(/\s+/)[0] || "");
    blocks.push(
      `<pre class="md-pre">` +
      `<span class="md-pre-bar">${lang ? `<span class="md-lang">${lang}</span>` : ""}` +
      `<button class="md-copy" type="button" title="Copy to clipboard">⧉ copy</button></span>` +
      `<code>${esc(code.replace(/^\n/, ""))}</code></pre>`
    );
    return `\n\n\x00MD${blocks.length - 1}\x00\n\n`;
  });
  // §17.2298 — HTML comments are markers for the engine (runbook-template
  // tags), never prose; escaped, they printed as literal "<!-- … -->" lines.
  // Fences are already stashed, so a comment inside a code block survives.
  text = text.replace(/<!--[\s\S]*?-->\n?/g, "");
  text = esc(text);
  // §17.2185 — every span that must not be rewritten by the emphasis/heading
  // passes is STASHED first: inline code, markdown links, then bare URLs. The
  // bare-URL pass used to run AFTER bold/italic/heading tags were inserted, so
  // `**https://x/y**` became <strong>https://x/y</strong> and the URL match ran
  // on into the tag — the href ended in "</strong>". Stashed before those
  // passes, a URL is never touched by them, and the emphasis wraps the stash.
  const emph = (s) => s
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>")
    // §17.2298 — `_text_` emphasis, only at word edges so snake_case names
    // and paths (deliverable_kind, /opt/a_b_c) are left alone.
    .replace(/(^|[\s(>])_([^_\s][^_\n]*?)_(?=$|[\s).,;:!?<])/gm, "$1<em>$2</em>");
  text = text
    // inline code — stashed like fences so a URL or emphasis inside `...` is
    // never rewritten by the passes below (§17.890).
    .replace(/`([^`\x00]+)`/g, (_, code) => {
      blocks.push(`<code>${code}</code>`);
      return `\x00MD${blocks.length - 1}\x00`;
    })
    // markdown links — stashed so the bare-URL pass below can't re-linkify
    // the href it just produced. The label keeps its emphasis.
    .replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g, (_, label, url) => {
      blocks.push(`<a href="${url}" rel="noopener" target="_blank">${emph(label)}</a>`);
      return `\x00MD${blocks.length - 1}\x00`;
    });
  // §17.890 — bare URLs become REAL links (research answers and fixes emit
  // plain https://… constantly; they rendered as dead text). The text is
  // already HTML-escaped, so cut the match at the first escaped delimiter
  // entity (a literal ", ', < or > can't appear unencoded in a URL), then
  // shed trailing punctuation that belongs to the sentence, not the URL —
  // including markdown emphasis markers (`**url**`, `*url*`, §17.2185).
  text = text.replace(/https?:\/\/[^\s\x00]+/gi, (m) => {
    const cut = m.search(/&(?:quot|#39|lt|gt);/);
    let url = cut === -1 ? m : m.slice(0, cut);
    const tail = m.slice(url.length);
    const trimmed = url.replace(/[.,;:!?)\]*]+$/, "");
    const rest = url.slice(trimmed.length) + tail;
    if (!trimmed) return m;
    blocks.push(`<a href="${trimmed}" rel="noopener" target="_blank">${trimmed}</a>`);
    return `\x00MD${blocks.length - 1}\x00${rest}`;
  });
  text = emph(text
    // §17.2298 — a thematic break ("---" alone on a line) printed as text.
    .replace(/^(?:-{3,}|\*{3,})\s*$/gm, "<hr>")
    .replace(/^###### (.*)$/gm, "<h6>$1</h6>")
    .replace(/^##### (.*)$/gm, "<h5>$1</h5>")
    .replace(/^#### (.*)$/gm, "<h4>$1</h4>")
    .replace(/^### (.*)$/gm, "<h3>$1</h3>")
    .replace(/^## (.*)$/gm, "<h2>$1</h2>")
    .replace(/^# (.*)$/gm, "<h1>$1</h1>"));
  // ordered lists (§17.854 audit G8 — assist guidance arrives as `1. … 2. …`
  // numbered steps; without this they flattened to <p> with <br>, losing the
  // step structure in the surface most dependent on it). Runs BEFORE unordered
  // so a `1.` line isn't consumed by the bullet rule.
  text = text.replace(/(?:^|\n)((?:\d+\. .*(?:\n|$))+)/g, (m, list) => {
    const items = list.trim().split(/\n/).map((li) => `<li>${li.replace(/^\d+\. /, "")}</li>`).join("");
    return `\n<ol>${items}</ol>`;
  });
  // unordered lists
  text = text.replace(/(?:^|\n)((?:[-*] .*(?:\n|$))+)/g, (m, list) => {
    const items = list.trim().split(/\n/).map((li) => `<li>${li.replace(/^[-*] /, "")}</li>`).join("");
    return `\n<ul>${items}</ul>`;
  });
  // paragraphs / line breaks (a stashed fence stands alone — never wrapped).
  // §17.890 — inline stashes (code spans, links) share the sentinel now, so
  // resolve a standalone sentinel and only skip wrapping for true blocks
  // (<pre>); a paragraph that merely STARTS with an inline stash still wraps.
  text = text
    .split(/\n{2,}/)
    .map((p) => {
      // §17.2304 — a heading with its text on the very next line ("## Risk\nRuns as
      // root…") is ONE block; it used to count as a heading block, so the text after
      // it was never wrapped and lost paragraph styling. Split the heading off.
      const lead = p.match(/^(\s*<h\d>.*<\/h\d>)\n([\s\S]+)$/);
      if (lead && !/^\s*<(h\d|ul|ol|pre|blockquote|hr)/.test(lead[2])) return `${lead[1]}\n<p>${lead[2].replace(/\n/g, "<br>")}</p>`;
      const solo = p.match(/^\s*\x00MD(\d+)\x00\s*$/);
      const isBlock = solo
        ? (blocks[Number(solo[1])] || "").startsWith("<pre")
        : /^\s*<(h\d|ul|ol|pre|blockquote|hr)/.test(p);
      return isBlock ? p : `<p>${p.replace(/\n/g, "<br>")}</p>`;
    })
    .join("\n");
  text = text.replace(/\x00MD(\d+)\x00/g, (_, i) => blocks[Number(i)] ?? "");
  return text;
}

/** §17.890 — right-click copy was effectively impossible in the chat views:
 * every streamed frame force-scrolled the transcript to the bottom, and full
 * re-renders destroyed the active selection out from under the native context
 * menu (its Copy then acts on a selection that no longer exists; a fast
 * Ctrl+C raced the churn and usually won — hence "Ctrl+C works, right-click
 * doesn't"). Two helpers fix the class:
 * - stickyScroll(elm): returns a scroll-to-bottom fn that only fires while
 *   the user is already pinned near the bottom — reading back or selecting
 *   above never gets yanked.
 * - selectionWithin(elm): true while the user holds a live selection inside
 *   elm — callers defer destructive re-renders until it clears. */
export function stickyScroll(elm) {
  let pinned = true;
  elm.addEventListener("scroll", () => {
    pinned = elm.scrollHeight - elm.scrollTop - elm.clientHeight < 48;
  });
  return () => { if (pinned) elm.scrollTop = elm.scrollHeight; };
}

export function selectionWithin(elm) {
  const sel = document.getSelection();
  if (!sel || sel.isCollapsed || !sel.rangeCount) return false;
  const n = sel.getRangeAt(0).commonAncestorContainer;
  return elm.contains(n.nodeType === 1 ? n : n.parentNode);
}

/** Copy text to clipboard; returns a promise. */
export async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

/** §17.820 — swap arr[i] with arr[i+delta] in place (reorder verbs).
 * Returns true if the swap happened, false when it would fall off either
 * end. Pure array semantics extracted from the plan view so the reorder
 * permutation the server receives is unit-testable. */
// §17.896 — the "current job" the sidebar pins.
//
// The operator finding: "the DAG is rather difficult to locate with all the
// options along the left bar." §17.859 was right to collapse a job's six peer
// views into hub tabs, but it left the DAG reachable ONLY as a tab you find
// after picking a job out of a list — from anywhere else in the app it was
// three navigations away and named "Plan", not "DAG". Remembering the job the
// operator last opened lets the chrome pin ⬡ DAG · ▶ Run · ▤ Output at the top
// of the sidebar, so the canvas is one click from every surface.
//
// Deliberately localStorage, not in-memory: it survives a reload, which is
// when an operator is most likely to have lost their place. Writes are
// best-effort — a private window with storage disabled degrades to no pin.
const CURRENT_JOB_KEY = "scaffold_current_job";

/** Remember the job the operator is looking at. Pass null to clear. */
export function setCurrentJob(job) {
  try {
    if (!job || !job.id) localStorage.removeItem(CURRENT_JOB_KEY);
    else
      localStorage.setItem(
        CURRENT_JOB_KEY,
        JSON.stringify({ id: job.id, title: job.title || "", status: job.status || "" })
      );
  } catch { /* storage disabled — the pin is a convenience, never a dependency */ }
  window.dispatchEvent(new CustomEvent("scaffold:currentjob"));
}

/** The pinned job, or null. Shape: {id, title, status}. */
export function currentJob() {
  try {
    const raw = JSON.parse(localStorage.getItem(CURRENT_JOB_KEY) || "null");
    return raw && raw.id ? raw : null;
  } catch {
    return null;
  }
}

/** §17.2185 — readable text for any error payload or thrown thing.
 * FastAPI `detail` can be a string, a 422 validation LIST
 * ([{loc, msg, type}]), or a dict ({error, message, …}); the /v1 OpenAI
 * surface answers {"error": {"message", "type"}}. Template-stringing the
 * non-string shapes printed "[object Object]" at the operator. api.js's
 * parseError runs every error body through this, so ApiError.detail is
 * always a string; views call errText(e) for anything else they catch.
 * (Promoted from assist.js §17.862/863.) */
export function detailText(d, depth = 0) {
  if (d == null || d === "") return "";
  if (typeof d === "string") return d;
  if (typeof d === "number" || typeof d === "boolean") return String(d);
  if (depth > 3) return "";
  if (Array.isArray(d)) {
    return d.map((item) => {
      if (item && typeof item === "object" && "msg" in item) {
        const loc = Array.isArray(item.loc)
          ? item.loc.filter((p) => p !== "body" && p !== "query" && p !== "path").join(".")
          : "";
        return loc ? `${loc}: ${item.msg}` : String(item.msg);
      }
      return detailText(item, depth + 1);
    }).filter(Boolean).join("; ");
  }
  if (typeof d === "object") {
    for (const k of ["message", "error", "detail", "reason"]) {
      const t = detailText(d[k], depth + 1);
      if (t) return t;
    }
    try { return JSON.stringify(d).slice(0, 300); } catch { return String(d); }
  }
  return String(d);
}

export function errText(e) {
  if (e == null) return "Unexpected error";
  if (typeof e === "string") return e || "Unexpected error";
  return detailText(e.detail) || e.message || detailText(e) || "Unexpected error";
}

/** §17.2718 — the readable error plus the server's how-to-fix hint, when it sent one. */
export function errWithHint(e) {
  const hint = e && typeof e === "object" && typeof e.hint === "string" ? e.hint.trim() : "";
  const text = errText(e);
  return hint && !text.includes(hint) ? `${text} — ${hint}` : text;
}

export function moveItem(arr, i, delta) {
  const j = i + delta;
  if (j < 0 || j >= arr.length || i < 0 || i >= arr.length) return false;
  [arr[i], arr[j]] = [arr[j], arr[i]];
  return true;
}


// §17.1159 — the block hash the paste SENTINEL carries: FNV-1a 32-bit over the
// normalised block (lines trimmed, blanks + comments + any sentinel echo dropped).
// The SAME function lives in app/modules/assist_paste.py (block_hash); the
// Python test pins the fixture "qm status 110\nqm config 110" → "e958581d".
export function blockHash(block) {
  const lines = String(block || "").split("\n").map((l) => l.trim())
    .filter((l) => l && !l.startsWith("#") && !/^echo\s+"== S:[^"]+ =="$/.test(l));
  const bytes = new TextEncoder().encode(lines.join("\n"));
  let h = 0x811c9dc5;
  for (const b of bytes) { h ^= b; h = Math.imul(h, 0x01000193) >>> 0; }
  return h.toString(16).padStart(8, "0");
}

export function sentinelFor(step, block) {
  return `echo "== S:${step}/${blockHash(block)} =="`;
}
