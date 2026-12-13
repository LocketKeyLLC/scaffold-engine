// §17.2727 (review-1212 clients-5) — an 'Ask the engine' error stays on
// screen: it used to be written into the live bubble, which the finally{}
// re-render replaced, so the operator saw their question and nothing else.
import { test } from "node:test";
import assert from "node:assert/strict";

const { installFakeDom } = await import("./fixtures/fake_dom.mjs");
installFakeDom();
const store = new Map();
globalThis.sessionStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v), removeItem: (k) => store.delete(k) };
globalThis.requestAnimationFrame = (fn) => setTimeout(fn, 0);
globalThis.getSelection = () => ({ rangeCount: 0, isCollapsed: true });
globalThis.window.getSelection = globalThis.getSelection;

const sent = [];
const json = (status, body) => ({ ok: status < 400, status, statusText: `HTTP ${status}`, headers: { get: () => "application/json" },
  json: async () => body, text: async () => JSON.stringify(body) });
globalThis.fetch = async (url, init) => {
  if (url === "/v1/chat/completions") { sent.push(JSON.parse(init.body)); return json(404, { detail: "Not Found" }); }
  if (url.startsWith("/meta/domains")) return json(200, { domains: ["eng"] });
  if (url.startsWith("/v1/models")) return json(200, { data: [{ id: "scaffold-engine" }] });
  return json(404, { detail: "Not Found" });
};

const compose = (await import("../../app/ui/static/views/compose.js")).default;
const { persistable, chatRequestMessages } = await import("../../app/ui/static/views/compose.js");

test("a 404 on Ask leaves the 'switched off' message on screen, toasts it, and keeps it out of history and the next request", async () => {
  const container = document.createElement("div");
  document.body.append(container);
  const dispose = compose(container);
  const idea = container.querySelector("textarea");
  const askBtn = container.querySelectorAll("button").find((b) => b.textContent === "Ask the engine");
  assert.ok(askBtn, "admin sees the Ask verb");
  idea.value = "What's running right now?";
  askBtn.click();
  for (let i = 0; i < 20 && askBtn.textContent !== "Ask the engine"; i++) await new Promise((r) => setTimeout(r, 5));
  const transcript = container.querySelector(".compose-transcript");
  assert.match(transcript.textContent, /switched off/, "the error is visible after the re-render");
  assert.match(transcript.textContent, /What's running right now\?/);
  const toasts = document.body.querySelectorAll(".toast");
  assert.ok(toasts.some((t) => /switched off/.test(t.textContent)), "and toasted");
  const saved = JSON.parse(store.get("scaffold_chat_history"));
  assert.deepEqual(saved, [], "neither the unanswered question nor the error is persisted");
  assert.equal(idea.value, "What's running right now?", "the question is back in the box to retry");
  // the retry sends one user turn, not two in a row, and never the error text
  askBtn.click();
  for (let i = 0; i < 20 && sent.length < 2; i++) await new Promise((r) => setTimeout(r, 5));
  assert.deepEqual(sent[1].messages, [{ role: "user", content: "What's running right now?" }]);
  dispose();
});

test("persistable / chatRequestMessages drop ephemeral entries", () => {
  const ms = [{ role: "user", content: "a" }, { role: "assistant", content: "⚠ x", ephemeral: true }, { role: "assistant", content: "b" }];
  assert.deepEqual(persistable(ms).map((m) => m.content), ["a", "b"]);
  assert.deepEqual(chatRequestMessages(ms), [{ role: "user", content: "a" }, { role: "assistant", content: "b" }]);
});
