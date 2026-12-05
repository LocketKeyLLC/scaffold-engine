// §17.2182 — PDF ingestion goes through the SPA's key path.
//
// The standalone GET /research/pdf page 401'd in a browser (not auth-exempt)
// and its fetch POSTed with no X-API-Key. The upload is now api.upload() from
// the Research view: stored key in the header, multipart body, SSE frames back.
import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

globalThis.localStorage = {
  _m: new Map([["scaffold_api_key", "k-123"]]),
  getItem(k) { return this._m.get(k) ?? null; },
  setItem(k, v) { this._m.set(k, v); },
  removeItem(k) { this._m.delete(k); },
};

const api = await import("../../app/ui/static/api.js");
const { uploadPdf, isPdf, PDF_UPLOAD_PATH } = await import("../../app/ui/static/views/research_pdf.js");

function sseResp(text) {
  const bytes = new TextEncoder().encode(text);
  let sent = false;
  return {
    ok: true, status: 200, statusText: "OK",
    headers: { get: () => "text/event-stream" },
    body: { getReader: () => ({
      read: async () => (sent ? { done: true } : ((sent = true), { value: bytes, done: false })),
      cancel: async () => {},
    }) },
  };
}

let calls;
beforeEach(() => { calls = []; });

test("uploadPdf posts multipart WITH the stored key and streams frames", async () => {
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return sseResp('event: research_started\ndata: {"session_id":"s1","topic":"a.pdf"}\n\n'
      + 'event: research_complete\ndata: {"entries_ingested":3}\n\n');
  };
  const file = new File([new Uint8Array([37, 80, 68, 70])], "Paper.PDF", { type: "application/pdf" });
  const frames = [];
  for await (const f of uploadPdf(file, { extractor: "pypdf", domain: "eng" })) frames.push(f);
  assert.equal(calls.length, 1);
  const { url, init } = calls[0];
  assert.ok(url.startsWith(`${PDF_UPLOAD_PATH}?`), url);
  const q = new URLSearchParams(url.split("?")[1]);
  assert.equal(q.get("extractor"), "pypdf");
  assert.equal(q.get("domain"), "eng");
  assert.equal(init.method, "POST");
  assert.equal(init.headers["X-API-Key"], "k-123");
  assert.ok(!("Content-Type" in init.headers), "the browser must set the multipart boundary");
  assert.ok(init.body instanceof FormData);
  assert.equal(init.body.get("file").name, "Paper.PDF");
  assert.deepEqual(frames.map((f) => f.event), ["research_started", "research_complete"]);
  assert.equal(frames[1].data.entries_ingested, 3);
});

test("an empty domain is not sent (auto-detect), and a refusal is a readable ApiError", async () => {
  globalThis.fetch = async (url, init) => {
    calls.push({ url, init });
    return { ok: false, status: 413, statusText: "413", headers: { get: () => "application/json" },
      json: async () => ({ detail: "PDF exceeds 50MB cap" }), text: async () => "" };
  };
  const file = new File([new Uint8Array([1])], "big.pdf");
  await assert.rejects(async () => { for await (const _ of uploadPdf(file, { domain: "" })) { /* drain */ } },
    (e) => e.status === 413 && e.detail === "PDF exceeds 50MB cap");
  assert.ok(!new URLSearchParams(calls[0].url.split("?")[1]).has("domain"));
});

test("isPdf matches the endpoint's suffix rule", () => {
  assert.equal(isPdf({ name: "a.pdf" }), true);
  assert.equal(isPdf({ name: "A.PDF" }), true);
  assert.equal(isPdf({ name: "a.pdf.txt" }), false);
  assert.equal(isPdf(null), false);
});

test("the Research view mounts the PDF uploader", () => {
  const src = readFileSync(new URL("../../app/ui/static/views/research.js", import.meta.url), "utf8");
  assert.ok(/import \{ pdfUploader \} from "\.\/research_pdf\.js"/.test(src));
  assert.ok(/pdfUploader\(\{/.test(src));
});

void api;
