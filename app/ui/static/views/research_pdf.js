// §17.2182 — PDF ingestion from the Research view.
//
// The only PDF upload UI used to be the standalone GET /research/pdf page
// (app/templates/research_pdf_upload.html). That route is not auth-exempt, so
// a browser got a 401 before the page ever rendered — and even when it did,
// its fetch POSTed with no X-API-Key. The upload now lives here and goes
// through api.upload(), i.e. the same stored-key path as every other call;
// the old GET address redirects to this view.
//
// The row only gathers the file + extractor and drives the stream; the host
// view owns the feed (so PDF frames render exactly like a topic run's).
import * as api from "../api.js";
import { el, errText } from "../util.js";

export const PDF_EXTRACTORS = ["auto", "pypdf", "plumber"];
export const PDF_UPLOAD_PATH = "/research/pdf";

/** True for a file the endpoint accepts (it checks the `.pdf` suffix). */
export function isPdf(file) {
  return !!(file && typeof file.name === "string" && file.name.toLowerCase().endsWith(".pdf"));
}

/** Stream one PDF ingest: yields {event, data} frames from POST /research/pdf. */
export function uploadPdf(file, { extractor = "auto", domain = "", signal } = {}) {
  const fd = new FormData();
  fd.append("file", file, file.name);
  return api.upload(PDF_UPLOAD_PATH, fd, { query: { extractor, domain }, signal });
}

/**
 * The upload row. Hooks (all required):
 *   busy()            → true while the host already runs something
 *   begin(name)       → host clears its feed, arms Stop; returns an AbortSignal
 *   event(ev, data)   → one stream frame
 *   fail(message)     → a readable failure line
 *   end()             → the stream is over (success, failure or stop)
 *   domain()          → the host's domain field ("" = auto-detect)
 */
export function pdfUploader(hooks) {
  const file = el("input", { type: "file", accept: "application/pdf,.pdf", class: "input pdf-file", "aria-label": "PDF to ingest" });
  const extractor = el("select", { class: "input", "aria-label": "PDF text extractor", title: "auto = pypdf, falling back to pdfplumber" },
    ...PDF_EXTRACTORS.map((x) => el("option", { value: x, text: x === "auto" ? "extractor: auto" : `extractor: ${x}` })));
  const btn = el("button", { class: "btn", text: "📄 Ingest PDF", disabled: true });
  file.addEventListener("change", () => { btn.disabled = !isPdf(file.files && file.files[0]); });
  btn.addEventListener("click", async () => {
    const f = file.files && file.files[0];
    if (!isPdf(f) || hooks.busy()) return;
    btn.disabled = true;
    const signal = hooks.begin(f.name);
    try {
      for await (const { event, data } of uploadPdf(f, { extractor: extractor.value, domain: hooks.domain(), signal })) {
        hooks.event(event, data || {});
        if (event === "research_complete" || event === "error") break;
      }
    } catch (e) {
      if (!e || e.name !== "AbortError") hooks.fail(`Could not ingest ${f.name}: ${errText(e)}`);
    } finally {
      btn.disabled = !isPdf(file.files && file.files[0]);
      hooks.end();
    }
  });
  return el("div", { class: "row row-wrap pdf-upload" },
    el("span", { class: "dim", text: "Or ingest a PDF:" }), file, extractor, btn);
}
