// §17.2722 (review-1212 clients3-20) — a secret <NAME> typed into the run
// card's password field never reaches the plaintext command preview.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const { fillPreview } = await import("../../app/ui/static/views/theater.js");

test("plain values fill in; secret values show only that they are set; empty ones keep the placeholder", () => {
  const values = { DB_HOST: "db.lan.invalid", DB_PASSWORD: "hunter2-not-real", PORT: "" };
  const secret = new Set(["DB_PASSWORD"]);
  const cmd = "psql -h <DB_HOST> -p <PORT> --password=<DB_PASSWORD> && echo <DB_PASSWORD>";
  const out = fillPreview(cmd, (n) => values[n], secret);
  assert.equal(out, "psql -h db.lan.invalid -p <PORT> --password=<DB_PASSWORD: ••••• set> && echo <DB_PASSWORD: ••••• set>");
  assert.ok(!out.includes("hunter2"), "the secret never appears");
  assert.equal(fillPreview("x <DB_PASSWORD>", () => "", secret), "x <DB_PASSWORD>", "unset secret keeps the placeholder");
});

test("the run card builds its preview through fillPreview with the secret names", async () => {
  const { readFileSync } = await import("node:fs");
  const src = readFileSync(new URL("../../app/ui/static/views/theater.js", import.meta.url), "utf8");
  assert.match(src, /const secretNames = new Set\(inputs\.filter\(\(i\) => i\.secret\)/);
  assert.match(src, /const fill = \(c\) => fillPreview\(c, .*secretNames\)/);
});
