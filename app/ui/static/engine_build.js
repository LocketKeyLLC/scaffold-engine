// §17.3130 — which engine and which console this tab talks to, as words. Pure helpers (the node test lane drives
// them): the rail menu, Settings › About and the Scorecard all read the engine's own report — /auth/whoami's
// `engine` ({version, commit, dirty}, §17.3060) and `ui_build` (the console build the engine serves now).

export const UNKNOWN = "unknown";
export const SHORT_SHA = 8;

const isKnown = (v) => typeof v === "string" && v.trim() !== "" && v.trim() !== UNKNOWN;

/** The commit without its "-dirty" suffix; "" when the build never got one. */
export function bareCommit(commit) {
  return isKnown(commit) ? commit.trim().replace(/-dirty$/, "") : "";
}

/** "0123abcd" — the first 8 of the commit; "unknown" when the build never got one. */
export function shortSha(commit) {
  const c = bareCommit(commit);
  return c ? c.slice(0, SHORT_SHA) : UNKNOWN;
}

/** "v1.8.0 · 0123abcd", "+ local changes" when built from a modified checkout; null without an engine report. */
export function engineLine(engine) {
  if (!engine || typeof engine !== "object") return null;
  const v = isKnown(engine.version) ? engine.version : "version unknown";
  const c = bareCommit(engine.commit) ? shortSha(engine.commit) : "commit unknown";
  return `${v} · ${c}${engine.dirty ? " + local changes" : ""}`;
}

/** A tab loaded before a deploy: its own UI_BUILD differs from the one the engine serves now. Null when they
 *  match, or when the engine does not report one (an older engine — nothing to compare). */
export function consoleSkew(loaded, served) {
  if (!isKnown(served) || !isKnown(loaded) || loaded === served) return null;
  return `This tab runs console ${loaded}, but the engine now serves ${served}. Reload the page to load the current console.`;
}

/** How a measured run's commit relates to the running engine's — said plainly, never guessed. */
export function commitRelation(measured, running) {
  const m = bareCommit(measured);
  const r = bareCommit(running);
  if (!m) return { same: null, text: "The run did not record which engine commit it measured." };
  if (!r) return { same: null, text: `Measured on commit ${shortSha(m)}. This engine was built without a commit stamp, so the two cannot be compared.` };
  if (m === r) return { same: true, text: `Measured on commit ${shortSha(m)} — the commit this engine runs.` };
  return { same: false, text: `Measured on commit ${shortSha(m)}; this engine runs ${shortSha(r)}. The numbers describe a different build.` };
}
