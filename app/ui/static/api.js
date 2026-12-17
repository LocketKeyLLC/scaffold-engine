import { storage } from "./storage.js";
import { detailText } from "./util.js";
// Orchestrator API client. Same-origin fetch; X-API-Key from localStorage.
//
// SSE note: every streaming endpoint (/execute/all, /research, /assist/*/stream)
// is a POST requiring X-API-Key. Native EventSource can't POST or set headers,
// so we consume text/event-stream via fetch + a ReadableStream reader (see
// `stream()` below). This is the canonical way to drive the live views.

const KEY_STORAGE = "scaffold_api_key";

export function getKey() {
  return storage.get(KEY_STORAGE) || "";
}
export function setKey(k) {
  if (k) storage.set(KEY_STORAGE, k);
  else storage.remove(KEY_STORAGE);
  clearMemo("health");   // §17.2940 — the /health detail depends on the key: never serve the other key's answer
}
export function hasKey() {
  return !!getKey();
}

// §17.3020 — single sign-on. A browser signed in with SSO holds no key: its HttpOnly session cookie rides every
// same-origin fetch, and the server refuses a cookie-authenticated write (POST/PUT/PATCH/DELETE) unless it carries
// the session's CSRF token, which the server hands over in the readable `scaffold_csrf` cookie.
const CSRF_COOKIE = "scaffold_csrf";

/** The SSO session's CSRF token from document.cookie, or "" (no session, or not a browser). */
export function csrfToken() {
  let raw = "";
  try {
    raw = typeof document !== "undefined" && typeof document.cookie === "string" ? document.cookie : "";
  } catch {
    return "";   // cookies blocked: there is no session to protect
  }
  for (const part of raw.split(";")) {
    const i = part.indexOf("=");
    if (i > 0 && part.slice(0, i).trim() === CSRF_COOKIE) return part.slice(i + 1).trim();
  }
  return "";
}

function authHeaders(extra = {}) {
  const h = { ...extra };
  const k = getKey();
  if (k) h["X-API-Key"] = k;
  else {
    const c = csrfToken();
    if (c) h["X-CSRF-Token"] = c;   // §17.3020 — a key always wins; without one the session cookie authenticates
  }
  return h;
}

export class ApiError extends Error {
  // §17.2185 — `detail` is ALWAYS a readable string (callers template it into
  // toasts/panels); `data` keeps the server's structured detail (dict / 422
  // list / string) for the few callers that branch on its fields.
  constructor(status, detail, body, data) {
    const text = detailText(detail) || `HTTP ${status}`;
    super(text);
    this.name = "ApiError";
    this.status = status;
    this.detail = text;
    this.data = data === undefined ? detail : data;
    this.body = body;
    // §17.2718 (review-1212 clients3-26) — the server's how-to-fix line
    // (detail={error, hint}) has one reader: e.hint. Callers that read
    // the detail dict's hint after §17.2185 got undefined (detail is a string).
    const d = this.data;
    this.hint = d && typeof d === "object" && !Array.isArray(d) && typeof d.hint === "string" ? d.hint : "";
  }
}

async function parseError(resp) {
  let body = null;
  let detail = resp.statusText;
  let data;
  try {
    body = await resp.json();
    data = body?.detail ?? body?.error ?? body;
    detail = detailText(data) || resp.statusText;
  } catch {
    try {
      detail = (await resp.text()) || resp.statusText;
    } catch {
      /* ignore */
    }
  }
  return new ApiError(resp.status, detail, body, data);
}

/** JSON request. Returns parsed body (or null for 204). Throws ApiError. */
export async function req(path, { method = "GET", body, signal, query, headers: extra } = {}) {
  let url = path;
  if (query) {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) {
      if (v != null && v !== "") q.set(k, v);
    }
    const s = q.toString();
    if (s) url += (url.includes("?") ? "&" : "?") + s;
  }
  const headers = authHeaders({
    ...(body != null ? { "Content-Type": "application/json" } : {}),
    ...(extra || {}),
  });
  const resp = await fetch(url, {
    method,
    headers,
    body: body != null ? JSON.stringify(body) : undefined,
    signal,
  });
  if (!resp.ok) {
    _maybeSignalUnauthorized(resp.status);
    const err = await parseError(resp);
    const raw = resp.headers?.get?.("retry-after");
    const ra = raw == null || String(raw).trim() === "" ? NaN : Number(raw);   // Number(null) is 0: absent ≠ "now"
    err.retryAfter = Number.isFinite(ra) && ra >= 0 ? ra : null;   // §17.2880 — a 409 in-flight says when to retry
    throw err;
  }
  // §17.1115 — every successful mutation announces itself, so the job store
  // (store.js) can forget cached rows. This is the single funnel all API
  // calls pass through; views never have to remember to invalidate.
  if (method !== "GET") {
    clearMemo();   // §17.1122 — a write may have changed any shell read
    if (typeof window !== "undefined" && typeof window.dispatchEvent === "function") {
      try { window.dispatchEvent(new CustomEvent("scaffold:mutated", { detail: { method, path } })); } catch { /* never break a call */ }
    }
  }
  if (resp.status === 204) return null;
  const ct = resp.headers.get("content-type") || "";
  return ct.includes("application/json") ? resp.json() : resp.text();
}

export const get = (p, opts) => req(p, { ...opts, method: "GET" });
export const post = (p, body, opts) => req(p, { ...opts, method: "POST", body });
// §17.2880 — Idempotency-Key (§17.2910): one key per logical action, reused on every retry, so a submit whose
// answer was lost (a dropped connection, a double click, a second try after an error) replays the first result
// instead of creating a second job. crypto.getRandomValues, not randomUUID: the SPA is served over plain http on
// the LAN, which is not a secure context, and randomUUID is undefined there.
export function newIdempotencyKey() {
  const b = new Uint8Array(16);
  globalThis.crypto.getRandomValues(b);
  return "spa-" + Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
}

// The engine answers a repeat that arrives while the first is still running with 409 + Retry-After; the same key
// is sent again after that wait (capped) and the replay comes back. Any other error is the caller's.
export const IDEMPOTENT_409_TRIES = 6;
export async function idempotentPost(p, body, key, opts = {}, sleep = (ms) => new Promise((r) => setTimeout(r, ms))) {
  for (let attempt = 1; ; attempt++) {
    try {
      return await req(p, { ...opts, method: "POST", body, headers: { ...(opts.headers || {}), "Idempotency-Key": key } });
    } catch (e) {
      if (!(e instanceof ApiError) || e.status !== 409 || e.retryAfter == null || attempt >= IDEMPOTENT_409_TRIES) throw e;
      await sleep(Math.min(Math.max(e.retryAfter, 1), 5) * 1000);
    }
  }
}

export const patch = (p, body, opts) => req(p, { ...opts, method: "PATCH", body });
export const put = (p, body, opts) => req(p, { ...opts, method: "PUT", body });   // §17.1193
export const del = (p, opts) => req(p, { ...opts, method: "DELETE" });

/**
 * Consume an SSE endpoint as an async iterator of {event, data, id} objects.
 * `data` is JSON-parsed when possible, else the raw string; `id` is the frame's
 * SSE `id:` (null when it has none). Keepalive comment frames (": ...") are
 * skipped. Honors an AbortSignal for cancellation.
 *
 * §17.2134 — `lastEventId` is sent as `Last-Event-ID`, so a reconnect resumes
 * after the last event the caller rendered (the run broker replays the rest).
 * `idleMs` is a watchdog: when NOTHING arrives for that long — not an event,
 * not a keepalive comment — the iterator throws a `StreamIdleError`, which the
 * caller treats like any other drop (check status, reconnect). Without it a
 * half-open connection showed "running" forever.
 *
 * Usage:
 *   for await (const {event, data, id} of stream("/execute/all", {body:{job_id}})) { ... }
 */
// §17.2134/§17.2735 — the ONE stream watchdog for every live view (theater, research, assist): the run broker
// sends a keepalive after 15 s of quiet (settings.sse_keepalive_seconds) and the assist tail every 2 s
// (app/utils/sse.py), so 45 s of nothing means the connection is gone even though the socket never said so.
export const STREAM_IDLE_MS = 45000;

export class StreamIdleError extends Error {
  constructor(ms) {
    super(`no data or keepalive for ${Math.round(ms / 1000)}s`);
    this.name = "StreamIdleError";
  }
}

/** §17.2134 — resolve `p`, or reject with StreamIdleError after `ms` (0 = no watchdog). */
export function withIdleTimeout(p, ms) {
  if (!(ms > 0)) return p;
  let t;
  const idle = new Promise((_, reject) => { t = setTimeout(() => reject(new StreamIdleError(ms)), ms); });
  return Promise.race([p, idle]).finally(() => clearTimeout(t));
}

export async function* stream(path, { method = "POST", body, signal, lastEventId = null, idleMs = 0 } = {}) {
  const headers = { "Content-Type": "application/json", Accept: "text/event-stream" };
  if (lastEventId) headers["Last-Event-ID"] = String(lastEventId);
  const resp = await withIdleTimeout(fetch(path, {
    method,
    headers: authHeaders(headers),
    body: body != null ? JSON.stringify(body) : undefined,
    signal,
  }), idleMs);
  if (!resp.ok) {
    _maybeSignalUnauthorized(resp.status);
    throw await parseError(resp);
  }
  yield* readSse(resp, idleMs);
}

/**
 * §17.2182 — multipart upload that answers with an SSE stream (POST
 * /research/pdf). Same key path as every other call: X-API-Key from the
 * stored key (the retired GET /research/pdf page posted with NO key and
 * 401'd). The browser sets the multipart Content-Type + boundary itself.
 *
 *   for await (const {event, data} of upload("/research/pdf", fd, {query:{extractor:"auto"}})) { ... }
 */
export async function* upload(path, formData, { query, signal } = {}) {
  let url = path;
  if (query) {
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) {
      if (v != null && v !== "") q.set(k, v);
    }
    const s = q.toString();
    if (s) url += (url.includes("?") ? "&" : "?") + s;
  }
  const resp = await fetch(url, {
    method: "POST",
    headers: authHeaders({ Accept: "text/event-stream" }),
    body: formData,
    signal,
  });
  if (!resp.ok) {
    _maybeSignalUnauthorized(resp.status);
    throw await parseError(resp);
  }
  clearMemo();   // an ingest changes what shell reads return
  yield* readSse(resp);
}

async function* readSse(resp, idleMs = 0) {
  if (!resp.body) throw new ApiError(0, "No response body for stream");

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";

  try {
    while (true) {
      const { value, done } = await withIdleTimeout(reader.read(), idleMs);
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let sep;
      // SSE frames are separated by a blank line. Handle \n\n and \r\n\r\n.
      while ((sep = nextFrameBreak(buf)) !== -1) {
        const [end, skip] = sep;
        const raw = buf.slice(0, end);
        buf = buf.slice(end + skip);
        const evt = parseFrame(raw);
        if (evt) yield evt;
      }
    }
    const tail = parseFrame(buf);
    if (tail) yield tail;
  } finally {
    try {
      await reader.cancel();
    } catch {
      /* already closed */
    }
  }
}

function nextFrameBreak(buf) {
  const a = buf.indexOf("\n\n");
  const b = buf.indexOf("\r\n\r\n");
  if (a === -1 && b === -1) return -1;
  if (b !== -1 && (a === -1 || b < a)) return [b, 4];
  return [a, 2];
}

function parseFrame(raw) {
  if (!raw || !raw.trim()) return null;
  let event = "message";
  let id = null;
  const dataLines = [];
  for (const line of raw.split(/\r?\n/)) {
    if (!line || line.startsWith(":")) continue; // comment / keepalive
    const idx = line.indexOf(":");
    const field = idx === -1 ? line : line.slice(0, idx);
    let val = idx === -1 ? "" : line.slice(idx + 1);
    if (val.startsWith(" ")) val = val.slice(1);
    if (field === "event") event = val;
    else if (field === "data") dataLines.push(val);
    else if (field === "id") id = val;
  }
  if (dataLines.length === 0) return null;
  const dataStr = dataLines.join("\n");
  let data = dataStr;
  try {
    data = JSON.parse(dataStr);
  } catch {
    /* keep raw string */
  }
  return { event, data, id };
}

// ── §17.1122 — memoized shell reads ───────────────────────────────────
// Every first paint issued the same handful of requests more than once:
// /health twice (the sidebar poll's first tick + the dashboard), /status
// twice (the attention poll + the dashboard), /auth/account/status two or
// three times (boot, the first-run check, the dashboard). These are the
// app's "shell" reads: one in-flight request per key is shared by every
// caller, and the answer is reused for a short TTL. Any mutation clears
// the memo (see req()), so nothing stale survives a write.
const _memo = new Map();   // key → { value, at, inflight }

export function memoized(key, ttlMs, fn, now = () => Date.now()) {
  const m = _memo.get(key);
  if (m && m.inflight) return m.inflight;
  if (m && m.at != null && now() - m.at < ttlMs) return Promise.resolve(m.value);
  let p;
  try { p = Promise.resolve(fn()); } catch (e) { p = Promise.reject(e); }
  const entry = { value: m ? m.value : undefined, at: m ? m.at : null, inflight: null };
  entry.inflight = p.then((v) => { _memo.set(key, { value: v, at: now(), inflight: null }); return v; },
                          (e) => { _memo.set(key, { value: entry.value, at: entry.at, inflight: null }); throw e; });
  _memo.set(key, entry);
  return entry.inflight;
}

export function clearMemo(key) {
  if (key == null) _memo.clear(); else _memo.delete(key);
}

export const MEMO_TTL_MS = { health: 8000, status: 4000, account: 60000, firstRun: 60000 };

// ── Health (key-less liveness; the detail needs the key) ──────────────
// §17.2940 — /health answers without a key, but only with the verdict: the
// per-dependency `checks` (the status and setup views read them) come back
// only when X-API-Key is sent, so send it whenever there is one.
export function health() {
  return memoized("health", MEMO_TTL_MS.health, async () => {
    const resp = await fetch("/health", { headers: authHeaders() });
    return resp.json();
  });
}

/** The job overview (`/status`): shared by the dashboard and the attention poll. */
export function status() {
  return memoized("status", MEMO_TTL_MS.status, () => get("/status"));
}

/** First-run state (`/meta/first-run`), read once per minute at most. */
export function firstRun() {
  return memoized("firstRun", MEMO_TTL_MS.firstRun, () => get("/meta/first-run"));
}

// ── Admin account (§17.840 — password unlocks the console) ────────────

/** Public: {claimed, display_name, login_available}. Null on any failure
 *  (pre-§17.840 server) so the gate falls back to key-paste. */
export function accountStatus() {
  return memoized("account", MEMO_TTL_MS.account, async () => {
    try {
      const resp = await fetch("/auth/account/status");
      return resp.ok ? await resp.json() : null;
    } catch {
      return null;
    }
  });
}

/** Password → console credential. Throws ApiError (401 wrong password,
 *  429 throttled). On success the key is stored like a manual paste. */
export async function login(password) {
  const resp = await fetch("/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ password }),
  });
  if (!resp.ok) throw await parseError(resp);
  const out = await resp.json();
  if (out?.api_key) setKey(out.api_key);
  clearMemo();   // §17.1122
  return out;
}

/** §17.3020 — where "Sign in with <provider>" sends the browser (the engine redirects on to the provider). */
const SSO_LOGIN_PATH = "/auth/oidc/login";   // a server route the browser navigates to, not an SPA route
export function ssoLoginUrl(returnTo = "/ui/") {
  return `${SSO_LOGIN_PATH}?return_to=${encodeURIComponent(returnTo)}`;
}

/** Sign out: forget the stored key AND end the SSO session server-side (best-effort; cookies are cleared either
 *  way by the server's answer). */
export async function signOut() {
  setKey("");
  try {
    await fetch("/auth/logout", { method: "POST", headers: authHeaders() });
  } catch (e) {
    // offline: the stored key is gone; an SSO session then ends at its idle timeout
    console.warn("sign-out could not reach the engine:", e);
  }
  clearMemo();
}

/** Create/replace the admin account (requires the current session's key). */
export const setupAccount = (display_name, password) =>
  post("/auth/account/setup", { display_name, password });

// ── Identity (§17.815 / plan 5.3) ─────────────────────────────────────

// §17.815 — a 401 mid-session (rotated/revoked key) routes the operator back
// to the connect gate instead of every view failing with opaque toasts.
// Dispatched as an event so api.js stays UI-free; app.js owns the response.
// Guarded for non-browser contexts (the node test lane).
function _maybeSignalUnauthorized(status) {
  if (status === 401 && typeof window !== "undefined") {
    window.dispatchEvent(new CustomEvent("scaffold:unauthorized"));
  }
}

let _principal = null;

/** The cached /auth/whoami result ({identity, role, is_admin, key_id,
 *  multi_user, engine: {version, commit, dirty} (§17.3060), ui_build — the
 *  console build the engine serves (§17.3130)}) or null before login. */
export function principal() {
  return _principal;
}

/** Fetch + cache the caller's identity. Falls back to the single-user admin
 *  default on a pre-§17.815 server (404) so the SPA still works there. */
export async function whoami() {
  try {
    _principal = await get("/auth/whoami");
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) {
      _principal = {
        identity: "admin", role: "admin", is_admin: true,
        key_id: null, multi_user: false,
      };
    } else {
      throw e;
    }
  }
  return _principal;
}

/** Probe the key via /auth/whoami (also caches identity). True on success,
 *  false on 401; other failures (network) throw for separate surfacing. */
export async function validateKey() {
  try {
    await whoami();
    return true;
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) return false;
    throw e; // network / other — surface separately
  }
}

// §17.818 (plan 5.8) — single-source domain list for pickers, cached per
// session. Falls back to the historical constant on a pre-§17.818 server.
let _domains = null;
export async function domains() {
  if (_domains) return _domains;
  try {
    const res = await get("/meta/domains");
    _domains = res.domains || [];
  } catch {
    _domains = ["prompt", "rag", "llm", "spec", "eng", "eng_design"];
  }
  return _domains;
}
