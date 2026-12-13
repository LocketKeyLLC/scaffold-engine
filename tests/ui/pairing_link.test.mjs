// §17.2728 (review-1212 clients-11) — a pairing link never silently replaces
// a stored key (login CSRF), and the key travels in the fragment.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const { pairingKeyFrom, strippedUrl, pairingDecision, adoptPairingKey } = await import("../../app/ui/static/pairing.js");

const ADMIN = "sk-admin-made-up-0001";
const OTHER = "sk-other-made-up-0002";

function env({ stored = "", loc, mine = { identity: "admin", role: "admin" }, theirs = { identity: "mallory", role: "user" }, answer = false }) {
  let key = stored;
  const asked = [];
  const urls = [];
  return {
    asked, urls, key: () => key,
    deps: {
      loc, history: { replaceState: (_s, _t, u) => urls.push(u) },
      getKey: () => key, setKey: (k) => { key = k; },
      whoamiWith: async (k) => (k === ADMIN ? mine : k === OTHER ? theirs : null),
      ask: async (msg, opts) => { asked.push([msg, opts]); return answer; },
    },
  };
}

test("the key is read from the fragment, else the legacy query", () => {
  assert.deepEqual(pairingKeyFrom({ hash: `#key=${ADMIN}`, search: "" }), { key: ADMIN, source: "fragment" });
  assert.deepEqual(pairingKeyFrom({ hash: "#/jobs", search: `?key=${ADMIN}` }), { key: ADMIN, source: "query" });
  assert.deepEqual(pairingKeyFrom({ hash: "#/jobs", search: "" }), { key: "", source: null });
  assert.equal(strippedUrl({ pathname: "/ui/", search: `?key=${ADMIN}&x=1`, hash: "#/jobs" }), "/ui/?x=1#/jobs");
  assert.equal(strippedUrl({ pathname: "/ui/", search: "", hash: `#key=${ADMIN}` }), "/ui/#/");
});

test("decisions: first pairing adopts, the same key is a no-op, a different key asks", () => {
  assert.equal(pairingDecision("", ADMIN), "none");
  assert.equal(pairingDecision(ADMIN, ""), "adopt");
  assert.equal(pairingDecision(ADMIN, ADMIN), "same");
  assert.equal(pairingDecision(OTHER, ADMIN), "confirm");
});

test("first pairing: adopted without asking, and stripped from the address bar", async () => {
  const e = env({ loc: { pathname: "/ui/", search: "", hash: `#key=${ADMIN}` } });
  assert.equal(await adoptPairingKey(e.deps), "adopt");
  assert.equal(e.key(), ADMIN);
  assert.equal(e.asked.length, 0);
  assert.deepEqual(e.urls, ["/ui/#/"]);
});

test("a crafted link with someone else's key does not replace the admin's key unless confirmed", async () => {
  const declined = env({ stored: ADMIN, loc: { pathname: "/ui/", search: `?key=${OTHER}`, hash: "#/new" } });
  assert.equal(await adoptPairingKey(declined.deps), "kept");
  assert.equal(declined.key(), ADMIN, "the stored key survives");
  assert.equal(declined.asked.length, 1);
  assert.match(declined.asked[0][0], /signs in as mallory \(user\)\. You are signed in as admin \(admin\)/);
  assert.deepEqual(declined.urls, ["/ui/#/new"], "stripped either way");
  const accepted = env({ stored: ADMIN, answer: true, loc: { pathname: "/ui/", search: "", hash: `#key=${OTHER}` } });
  assert.equal(await adoptPairingKey(accepted.deps), "switched");
  assert.equal(accepted.key(), OTHER);
});

test("a link key that signs in as nobody is not offered", async () => {
  const e = env({ stored: ADMIN, loc: { pathname: "/ui/", search: "?key=sk-bogus", hash: "" } });
  assert.equal(await adoptPairingKey(e.deps), "kept");
  assert.equal(e.asked.length, 0);
  assert.equal(e.key(), ADMIN);
});

test("app.js adopts through adoptPairingKey, and the printed links use the fragment", () => {
  const root = new URL("../../", import.meta.url);
  const app = readFileSync(new URL("app/ui/static/app.js", root), "utf8");
  assert.match(app, /await adoptPairingKey\(\{/);
  assert.ok(!/api\.setKey\(urlKey/.test(app));
  assert.match(readFileSync(new URL("Makefile", root), "utf8"), /localhost:8000\/ui\/#key=\$\$key/);
  assert.match(readFileSync(new URL("scripts/bootstrap.sh", root), "utf8"), /localhost:8000\/ui\/#key=\$\{PAIR_KEY\}/);
});
