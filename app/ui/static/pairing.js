// §17.2728 (review-1212 clients-11) — the one-click pairing link (§17.840).
//
// `make bootstrap` printed /ui/?key=<operator key> and the SPA adopted it
// unconditionally, replacing any key already stored: a crafted link from
// another key holder logged the admin's browser into THEIR key, and what the
// admin then typed (ideas, secrets, answers) landed in jobs that key owns
// (login CSRF). Two changes:
//
//   * the link carries the key in the FRAGMENT (/ui/#key=…): browsers never
//     send a fragment to the server, so the key stays out of access logs and
//     proxies. The query form (?key=) is still read so old links work;
//   * a link key is adopted silently only when no key is stored (first
//     pairing) or it is the stored key. A DIFFERENT key is adopted only after
//     the operator confirms, told who each key signs in as.
//
// Either way the key is stripped from the address bar and history first.

/** Pure: the pairing key in a location, and where it was. */
export function pairingKeyFrom(loc) {
  const hash = String((loc && loc.hash) || "");
  const m = /^#key=([^&]*)/.exec(hash);
  if (m) {
    let k = "";
    try { k = decodeURIComponent(m[1]); } catch { k = ""; }
    if (k.trim()) return { key: k.trim(), source: "fragment" };
  }
  let q = null;
  try { q = new URLSearchParams(String((loc && loc.search) || "")).get("key"); } catch { q = null; }
  if (q && q.trim()) return { key: q.trim(), source: "query" };
  return { key: "", source: null };
}

/** Pure: the address to show once the key is stripped (path + other query params + route). */
export function strippedUrl(loc) {
  const params = new URLSearchParams(String((loc && loc.search) || ""));
  params.delete("key");
  const qs = params.toString();
  const hash = String((loc && loc.hash) || "");
  const route = /^#key=/.test(hash) ? "#/" : hash;
  return `${(loc && loc.pathname) || "/"}${qs ? `?${qs}` : ""}${route}`;
}

/** Pure: what to do with a link key given the stored one. */
export function pairingDecision(linkKey, storedKey) {
  if (!linkKey) return "none";
  if (!storedKey) return "adopt";
  if (linkKey === storedKey) return "same";
  return "confirm";
}

/**
 * Read, strip and (maybe) adopt the link key. Dependencies are injected so the
 * flow is testable: `whoamiWith(key)` → {identity, role} | null, `ask(msg, opts)` → bool (askConfirm).
 * Returns the decision that was carried out ("none" | "adopt" | "same" | "switched" | "kept").
 */
export async function adoptPairingKey({ loc, history, getKey, setKey, whoamiWith, ask }) {
  const { key } = pairingKeyFrom(loc);
  if (!key) return "none";
  try { history.replaceState(null, "", strippedUrl(loc)); } catch (e) { console.debug("pairing: could not strip the key from the address bar", e); }
  const decision = pairingDecision(key, getKey());
  if (decision === "adopt") { setKey(key); return "adopt"; }
  if (decision === "same") return "same";
  const [mine, theirs] = await Promise.all([
    whoamiWith(getKey()).catch(() => null),
    whoamiWith(key).catch(() => null),
  ]);
  const who = (p) => (p && (p.identity || p.display_name)) ? `${p.identity || p.display_name}${p.role ? ` (${p.role})` : ""}` : "an unknown key";
  if (!theirs) return "kept";   // the link's key does not sign in at all — nothing to switch to
  const ok = await ask(
    `This link signs in as ${who(theirs)}. You are signed in as ${who(mine)}. ` +
    "Anything you do after switching belongs to the link's key.",
    { title: "Switch to the key in this link?", confirmText: "Switch", danger: true });
  if (!ok) return "kept";
  setKey(key);
  return "switched";
}
