// Tiny hash router. Routes are "#/segment/:param" patterns.

const routes = [];
let notFound = null;
let current = null;
// §17.1116 (ledger U-6) — a view whose in-flight work dies with it (the
// research stream cancels the session on disconnect) registers a guard:
// a function returning a message while leaving would lose something, or
// null. Navigating away then asks first; a refusal restores the hash.
let navGuard = null;
let suppressNext = false;

export function setNavGuard(fn) {
  navGuard = typeof fn === "function" ? fn : null;
}

/** Pure: may the navigation from `fromPath` to `toPath` proceed? `confirmFn`
 *  is asked only when the guard has something to lose. */
export function navAllowed(guard, fromPath, toPath, confirmFn) {
  if (!guard || fromPath === toPath) return true;
  const msg = guard(toPath);
  if (!msg) return true;
  return !!confirmFn(msg);
}

export function route(pattern, handler) {
  const parts = pattern.split("/").filter(Boolean);
  routes.push({ pattern, parts, handler });
}

export function setNotFound(handler) {
  notFound = handler;
}

// §17.2714 (review-1212 clients-15) — a hash segment is untrusted text: a
// pasted or truncated link ("#/job/abc%E0") makes decodeURIComponent throw
// URIError, which used to escape dispatch (no view change, a global "URI
// malformed" toast). A malformed escape now means "no route" → notFound. Job
// ids are UUIDs everywhere in the engine, so a job param that is not one is
// refused here, before a view interpolates it into an API path.
const UUID_PARAM_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const UUID_PARAMS = new Set(["jobId", "jobA", "jobB"]);

/** Pure: decode one path segment for `name`; null when it is malformed or a
 *  job-id param is not a UUID. */
export function decodeParam(name, seg) {
  let v;
  try { v = decodeURIComponent(seg); } catch { return null; }
  if (UUID_PARAMS.has(name) && !UUID_PARAM_RE.test(v)) return null;
  return v;
}

export function matchRoute(path) {
  return match(path);
}

function match(path) {
  const segs = path.split("/").filter(Boolean);
  for (const r of routes) {
    if (r.parts.length !== segs.length && !r.parts.some((p) => p.endsWith("?")))
      continue;
    const params = {};
    let ok = true;
    for (let i = 0; i < r.parts.length; i++) {
      const p = r.parts[i];
      const optional = p.endsWith("?");
      const name = optional ? p.slice(1, -1) : p.startsWith(":") ? p.slice(1) : null;
      const seg = segs[i];
      if (name) {
        if (seg == null && !optional) {
          ok = false;
          break;
        }
        if (seg != null) {
          const v = decodeParam(name, seg);
          if (v == null) { ok = false; break; }
          params[name] = v;
        }
      } else if (p !== seg) {
        ok = false;
        break;
      }
    }
    if (ok && (segs.length === r.parts.length || r.parts.some((p) => p.endsWith("?"))))
      return { route: r, params };
  }
  return null;
}

export function currentPath() {
  const h = location.hash.replace(/^#/, "");
  return h || "/";
}

/** Pure: do two hashes name the same page? ("#/job/x/run" == "/job/x/run/") */
export function sameHash(a, b) {
  const norm = (h) => String(h || "").replace(/^#/, "").replace(/\/+$/, "") || "/";
  return norm(a) === norm(b);
}

/** Go to `path`. §17.2755 (review-1212 clients3-4) — the browser fires no hashchange for the
 *  hash it already shows, so navigating to the current page used to do nothing (the Run tab's
 *  "Walk me through it" started the session and then sat at "Starting…"). An equal hash now
 *  re-runs the current route, so the view re-renders from what the server now holds (any
 *  mutating call has already invalidated the job store, store.js). */
export function navigate(path) {
  const target = path.startsWith("#") ? path : "#" + path;
  if (sameHash(location.hash, target)) { redispatch(); return; }
  location.hash = target;
}

/** Read the current route params (for the active view). */
export function getCurrent() {
  return current;
}

/** Re-run the current route's handler (a chrome rebuild after re-auth). */
export function redispatch() {
  if (typeof _dispatch === "function") _dispatch({ force: true });
}
let _dispatch = null;

export function start() {
  const dispatch = ({ force = false } = {}) => {
    if (suppressNext) { suppressNext = false; return; }   // the hash restore below
    const path = currentPath();
    if (!force && current && !navAllowed(navGuard, current.path, path, (msg) => window.confirm(msg))) {
      suppressNext = true;
      location.hash = "#" + current.path;
      return;
    }
    const m = match(path);
    if (m) {
      current = { path, params: m.params };
      m.route.handler(m.params, path);
    } else if (notFound) {
      current = { path, params: {} };
      notFound(path);
    }
  };
  _dispatch = dispatch;
  window.addEventListener("hashchange", () => dispatch());
  dispatch();
}
