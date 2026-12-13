// §17.816 (plan 5.4b) — RAG view: retrieval search with the uncertainty flags
// the audit found hidden from operators (below_threshold / degraded /
// keyword_backend / skipped_rerank), plus the dedup log. Ingestion happens via
// Research (topic/url/pdf) and GT extraction — this view links there instead
// of pretending a direct-ingest endpoint exists.
import * as api from "../api.js";
import { el, mount, latestRequest } from "../util.js";
import { emptyState, errorPanel, loading, toast } from "../components.js";

// §17.2295 — dedup_log rows carry action_taken (rejected = a near-duplicate
// that was not stored; versioned = stored as a newer version of an entry).
const DEDUP_ACTION = {
  rejected: ["Duplicate — not stored", "st-skipped"],
  versioned: ["Stored as a new version", "st-completed"],
};

export function dedupBadge(action) {
  const [text, cls] = DEDUP_ACTION[action] || [action || "unknown", "plain"];
  return el("span", { class: `badge ${cls}`, text, title: action || "" });
}

// §17.2305 — Pure: what the corpus holds, for the Search tab before any
// query. Tags are merged case-insensitively (zfs/ZFS/OpenZFS-style splits) and
// the format tags that describe HOW an entry was stored, not what it is
// about, are left out of the topics.
const FORMAT_TAGS = new Set(["prose", "code", "github-repo", "version", "api"]);   // normalized form
export function corpusSummary(stats, { topics = 14 } = {}) {
  if (!stats || stats.total_entries == null) return null;
  const domains = Object.entries(stats.domains || {}).sort((a, b) => b[1] - a[1]);
  const merged = new Map();
  for (const [tag, n] of Object.entries(stats.tags || {})) {
    const k = String(tag).toLowerCase().replace(/[\s_]+/g, "-");
    if (FORMAT_TAGS.has(k)) continue;
    const cur = merged.get(k) || { tag: k, n: 0 };
    cur.n += n;
    merged.set(k, cur);
  }
  const top = [...merged.values()].sort((a, b) => b.n - a.n).slice(0, topics).map((t) => [t.tag, t.n]);
  return { total: stats.total_entries, domains, topics: top };
}

export default function rag(container, params, opts = {}) {
  const embedded = !!(opts && opts.embedded);
  let disposed = false;

  const query = el("input", {
    class: "input rag-query",
    "aria-label": "Search the knowledge base",
    placeholder: "Search the knowledge base…",
  });
  const domain = el(
    "select",
    { class: "input input-sm", "aria-label": "Domain" },
    el("option", { value: "", text: "all domains" })
  );
  api.domains().then((ds) => ds.forEach((d) => domain.append(el("option", { value: d, text: d }))));
  const history = el("input", { type: "checkbox", "aria-label": "Include history" });
  const searchBtn = el("button", { class: "btn btn-primary", text: "Search" });
  const resultsBox = el("div", { class: "rag-results" });

  // §17.2305 — before a search, the results area says what there is to find.
  async function loadCorpus() {
    try {
      const sum = corpusSummary(await api.get("/gt/stats"));
      if (!sum || disposed || resultsBox.childElementCount) return;
      const fmt = (n) => Number(n).toLocaleString("en-US");
      mount(resultsBox, el("div", { class: "card card-pad corpus-card" },
        el("div", { class: "row row-wrap corpus-head" },
          el("span", { class: "corpus-total", text: fmt(sum.total) }),
          el("span", { class: "dim", text: "entries the engine has read" })),
        el("div", { class: "corpus-label faint", text: "By domain — pick one to search only there" }),
        el("div", { class: "row row-wrap corpus-chips" }, ...sum.domains.map(([d, n]) =>
          el("button", { class: "btn btn-sm home-chip", text: `${d} · ${fmt(n)}`, onClick: () => { domain.value = d; query.focus(); } }))),
        el("div", { class: "corpus-label faint", text: "Most-covered topics — pick one to search it" }),
        el("div", { class: "row row-wrap corpus-chips" }, ...sum.topics.map(([t, n]) =>
          el("button", { class: "btn btn-sm btn-ghost corpus-topic", text: t, title: `${fmt(n)} entries`, onClick: () => { query.value = t; search(); } })))));
    } catch (e) {
      console.debug("knowledge: /gt/stats unavailable — no corpus summary", e);
    }
  }

  // §17.2764 (review-1212 clients3-15) — Enter while a search is in flight starts a new one; the older
  // request is aborted and its answer, if it still lands, is dropped (it used to win when it arrived last
  // and showed results for the old query under the new one).
  const searches = latestRequest();
  async function search() {
    const q = query.value.trim();
    if (!q) {
      toast("Enter a query first.", "err");
      return;
    }
    const turn = searches.begin();
    searchBtn.disabled = true;
    mount(resultsBox, loading("Searching… (rerank can take ~10–20 s on CPU)"));
    try {
      const res = await api.post("/rag", {
        query: q,
        top_k: 10,
        domain: domain.value || null,
        include_history: history.checked,
      }, { signal: turn.signal });
      if (!turn.current() || disposed) return;
      renderResults(res);
    } catch (e) {
      if (!turn.current() || disposed) return;   // superseded or left: the newer search owns the box
      mount(resultsBox, errorPanel(e, search));
    } finally {
      if (turn.current()) searchBtn.disabled = false;
    }
  }

  function flagBadges(res) {
    // §17.812 Phase-2 work made these honest — surface them, don't bury them.
    const meta = res.metadata || {};
    const flags = [];
    if (res.below_threshold) flags.push(["below threshold — low confidence", "warn"]);
    if (res.degraded || meta.degraded) flags.push(["degraded — partitions failed", "err"]);
    if (meta.skipped_rerank || res.skipped_rerank) flags.push(["rerank skipped", "warn"]);
    if (meta.reranker_backend && /rrf/i.test(String(meta.reranker_backend)))
      flags.push(["RRF fallback (reranker down)", "err"]);
    if (meta.keyword_backend && /like/i.test(String(meta.keyword_backend)))
      flags.push(["keyword: LIKE fallback (BM25 unavailable)", "warn"]);
    (res.warnings || []).forEach((w) => {
      if (w !== "below_threshold") flags.push([String(w), "warn"]);
    });
    return flags.map(([text, cls]) => el("span", { class: `badge ${cls}`, text }));
  }

  function renderResults(res) {
    if (disposed) return;
    const items = res.results || [];
    if (!items.length) {
      mount(
        resultsBox,
        el("div", { class: "row rag-flags" }, ...flagBadges(res)),
        emptyState({
          icon: "◎",
          title: "No results",
          body: "Nothing crossed the confidence threshold. Add knowledge from the Research tab.",
        })
      );
      return;
    }
    mount(
      resultsBox,
      el("div", { class: "row rag-flags" }, ...flagBadges(res)),
      ...items.map((r, i) =>
        el(
          "div",
          { class: "card card-pad rag-hit" },
          el(
            "div",
            { class: "row rag-hit-head" },
            el("strong", { text: `#${i + 1}` }),
            el("span", { class: "badge", text: `score ${Number(r.scores?.final ?? r.scores?.rerank ?? 0).toFixed(3)}` }),
            r.domain ? el("span", { class: "badge", text: r.domain }) : null,
            r.version > 1 ? el("span", { class: "badge", text: `v${r.version}` }) : null,
            r.source_type ? el("span", { class: "faint", text: r.source_type }) : null,
            r.source_url
              ? el("a", { class: "faint", href: r.source_url, target: "_blank", rel: "noopener", text: "source" })
              : null
          ),
          r.title ? el("div", { class: "rag-hit-title", text: r.title }) : null,
          el("div", { class: "rag-hit-text", text: (r.content || "").slice(0, 1200) })
        )
      )
    );
  }

  async function loadDedup(box) {
    try {
      const res = await api.get("/rag/dedup", { query: { limit: 10 } });
      const rows = res.entries || res.items || [];
      if (!rows.length) {
        mount(box, el("div", { class: "faint", text: "No recent dedup decisions." }));
        return;
      }
      mount(
        box,
        el(
          "table",
          { class: "table" },
          el("thead", {}, el("tr", {},
            el("th", { text: "When" }), el("th", { text: "Action" }),
            el("th", { text: "Similarity" }), el("th", { text: "Matched entry" }))),
          el("tbody", {}, ...rows.map((d) =>
            el("tr", {},
              el("td", { class: "faint", text: (d.created_at || "").slice(0, 19) }),
              el("td", {}, dedupBadge(d.action_taken)),
              el("td", { text: d.similarity_score != null ? Number(d.similarity_score).toFixed(3) : "—" }),
              el("td", { class: "faint mono", text: d.existing_entry_id || "—" }))
          ))
        )
      );
    } catch (e) {
      mount(box, el("div", { class: "faint", text: `dedup log unavailable: ${e.detail || e.message}` }));
    }
  }

  searchBtn.addEventListener("click", search);
  query.addEventListener("keydown", (e) => {
    if (e.key === "Enter") search();
  });

  const dedupBox = el("div", {}, loading("Loading dedup log…"));
  mount(
    container,
    embedded ? null : el(
      "div",
      { class: "view-header" },
      el(
        "div",
        {},
        el("h1", { text: "Knowledge (RAG)" }),
        el("div", {
          class: "sub",
          text: "Search the corpus with honest uncertainty flags. Ingest new knowledge via Research (topic / url / pdf) or GT extraction.",
        })
      )
    ),
    embedded ? el("p", { class: "dim hub-lede", text: "Search what the engine has read. Results say how confident they are; add knowledge from the Research tab." }) : null,
    el(
      "div",
      { class: "card card-pad" },
      el("div", { class: "row rag-controls" }, query, domain,
        el("label", { class: "row faint rag-history" }, history, " include superseded history"),
        searchBtn)
    ),
    resultsBox,
    el("h2", { class: "rag-dedup-title", text: "Recent dedup decisions" }),
    dedupBox
  );
  loadDedup(dedupBox);
  loadCorpus();
  query.focus();

  return () => {
    disposed = true;
    searches.abort();
  };
}
