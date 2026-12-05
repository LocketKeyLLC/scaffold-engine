// §17.1059 — the ONE place the SPA touches localStorage. Site-data blocked,
// some private-mode configurations and thumbnail/preview contexts make every
// localStorage access THROW; the first read on the boot path was the API key
// (api.js), so such a browser died with an uncaught exception instead of
// showing the login card. Every read/write goes through here and degrades to
// "no stored value" — the page must render correctly without one.
export const storage = {
  get(key, fallback = null) {
    try { const v = localStorage.getItem(key); return v === null ? fallback : v; } catch { return fallback; }
  },
  set(key, value) {
    try { localStorage.setItem(key, value); return true; } catch { return false; }
  },
  remove(key) {
    try { localStorage.removeItem(key); return true; } catch { return false; }
  },
};

// §17.2186 — the same contract for sessionStorage. A bare
// sessionStorage.setItem on the Start path threw when storage was blocked, so
// the click handler died with the button stuck on "Starting…"; on the retry
// path it threw AFTER the POST succeeded and the catch toasted a false
// "Could not retry". A blocked store now just means "no hand-off".
export const session = {
  get(key, fallback = null) {
    try { const v = sessionStorage.getItem(key); return v === null ? fallback : v; } catch { return fallback; }
  },
  set(key, value) {
    try { sessionStorage.setItem(key, value); return true; } catch { return false; }
  },
  remove(key) {
    try { sessionStorage.removeItem(key); return true; } catch { return false; }
  },
};

// §17.818 — the one-shot "start the run when the theater opens" hand-off.
const AUTORUN_KEY = "scaffold_autorun";
/** Ask the run theater to start `jobId` when it opens. False when the browser
 * blocks storage (the theater then simply opens with its Run button). */
export function handOffAutorun(jobId) {
  return session.set(AUTORUN_KEY, jobId);
}
/** True (once) when a hand-off for `jobId` is pending; consumes it. */
export function takeAutorun(jobId) {
  if (session.get(AUTORUN_KEY) !== jobId) return false;
  session.remove(AUTORUN_KEY);
  return true;
}
