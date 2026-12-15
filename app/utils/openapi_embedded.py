"""§17.1929 — an API reference page that carries its endpoint as an OpenAPI document in the HTML, rendered as text.

A reference site built on an OpenAPI renderer ships each endpoint's method, path, parameters, request body and response
fields as JSON in a `<script>` block (a server-side-render payload), and draws the tables in the browser: text
extraction keeps the one-line summary and nothing else. Live (follow-up 5b4880c0, 2026-11-05): Alpaca's "Create an
Order" page is 826 KB with `time_in_force` 30 times in that JSON; trafilatura kept 334 characters -- under the 400 the
research keeps -- so the research said "the Create an Order reference page was not retrieved", and the audit could not
verify one order field the code sends. Pure, bounded, fail-soft: a page with no such document gives "".
"""
from __future__ import annotations

import html as _html
import json
import re

_SCRIPT_OPEN_RE = re.compile(r"<script\b", re.I)
_SCRIPT_CLOSE_RE = re.compile(r"</script\s*>", re.I)
_MAX_SCRIPT_BLOCKS = 500
_JSONISH_RE = re.compile(r"""type\s*=\s*["'](?:application/(?:[\w.+-]*json|x-ssr-props)|text/json)["']""", re.I)
_DATA_JSON_RE = re.compile(r"""data-json\s*=\s*"([^"]*)\"""", re.I)
#: the heading the rendered reference goes under in a page's extracted text
SECTION_HEAD = "API reference (from the page's embedded OpenAPI document):\n"
_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")
_MAX_DEPTH = 4
_MAX_FIELDS = 80
#: §17.2643 — schema nodes one document's walk may visit, and how deep any descent may go
_MAX_NODES = 2000
_MAX_WALK_DEPTH = 12
#: §17.2931 — `$ref` hops one lookup may follow. Each lookup is not a budgeted node, so a 3,000-hop chain (180 KB)
#: re-walked per parameter took 44 s; a real schema's alias chain is a handful of hops.
_MAX_REF_HOPS = 32


def _docs(obj, found: list[dict], depth: int = 0) -> None:
    if depth > 12 or len(found) >= 4:
        return
    if isinstance(obj, dict):
        if isinstance(obj.get("paths"), dict) and ("openapi" in obj or "swagger" in obj):
            found.append(obj)
            return
        for v in obj.values():
            _docs(v, found, depth + 1)
    elif isinstance(obj, list):
        for v in obj[:200]:
            _docs(v, found, depth + 1)


class Budget:
    """§17.2643 — the work one document's walk may do. Every schema node visited (`_fields`, `_kind`) ticks
    `nodes`; at `max_nodes` the walk stops. Without it nested allOf/oneOf/anyOf over shared `$ref`s expanded
    exponentially (a 2 KB page took seconds at 20 levels, hours at 30) on a research fetch's worker thread."""

    __slots__ = ("nodes", "max_nodes")

    def __init__(self, max_nodes: int = _MAX_NODES) -> None:
        self.nodes = 0
        self.max_nodes = max_nodes

    def tick(self) -> bool:
        """True while the walk may go on (and counts this visit)."""
        if self.nodes >= self.max_nodes:
            return False
        self.nodes += 1
        return True

    @property
    def spent(self) -> bool:
        return self.nodes >= self.max_nodes


def _ref_chain(doc: dict, node, seen: frozenset = frozenset()) -> tuple[dict, frozenset]:
    """`node` with its local `$ref` chain followed (at most `_MAX_REF_HOPS` hops), and the refs followed on the way."""
    hops = 0
    while isinstance(node, dict) and isinstance(node.get("$ref"), str) and node["$ref"].startswith("#/"):
        ref = node["$ref"]
        if ref in seen or hops >= _MAX_REF_HOPS:
            return {}, seen
        hops += 1
        seen = seen | {ref}
        cur = doc
        for part in ref[2:].split("/"):
            cur = cur.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(cur, dict) else None
        node = cur if isinstance(cur, dict) else {}
    return (node if isinstance(node, dict) else {}), seen


def _ref(doc: dict, node, seen: frozenset = frozenset()):
    """`node` with a local `$ref` (`#/components/schemas/Order`) followed; the target itself when it is one."""
    return _ref_chain(doc, node, seen)[0]


def _kind(doc: dict, s: dict, budget: Budget | None = None, depth: int = 0) -> str:
    budget = budget if budget is not None else Budget()
    if not budget.tick() or depth > _MAX_DEPTH:
        return ""
    s = _ref(doc, s)
    t = s.get("type") or ("object" if "properties" in s or "additionalProperties" in s else "")
    if isinstance(t, list):
        t = " or ".join(str(x) for x in t)
    if t == "array":
        return f"array of {_kind(doc, s.get('items') or {}, budget, depth + 1) or 'items'}"
    out = str(t or "")
    if s.get("format"):
        out += f" ({s['format']})"
    if s.get("enum") and isinstance(s["enum"], list):
        out += " one of " + ", ".join(str(e) for e in s["enum"][:12])
    return out


def _desc(s: dict) -> str:
    d = re.sub(r"\s+", " ", str(s.get("description") or "")).strip()
    return f" -- {d[:200]}" if d else ""


def _fields(doc: dict, schema, prefix: str, out: list[str], depth: int = 0,
            budget: Budget | None = None, expanding: frozenset = frozenset()) -> None:
    """The fields of `schema` as lines into `out`. Bounded three ways (§17.2643): the shared `budget` (checked
    on entry, with `_MAX_FIELDS`), `depth` (raised on every descent: properties, additionalProperties, items and
    allOf/oneOf/anyOf), and `expanding` — the `$ref`s already being expanded on THIS path, so a schema that
    refers to itself stops instead of recursing until RecursionError."""
    budget = budget if budget is not None else Budget()
    if len(out) >= _MAX_FIELDS or depth > _MAX_WALK_DEPTH or not budget.tick():
        return
    s, refs = _ref_chain(doc, schema)
    if refs & expanding:
        return
    expanding = expanding | refs
    for key in ("allOf", "oneOf", "anyOf"):
        parts = s.get(key)
        for part in parts if isinstance(parts, list) else []:
            _fields(doc, part, prefix, out, depth + 1, budget, expanding)
    if s.get("type") == "array" or "items" in s:
        _fields(doc, s.get("items") or {}, prefix + "[]", out, depth + 1, budget, expanding)
        return
    props = s.get("properties") or {}
    if not isinstance(props, dict):
        return
    req = set(r for r in (s.get("required") or []) if isinstance(r, str)) if isinstance(s.get("required"), list) else set()
    for name, raw_sub in props.items():
        if len(out) >= _MAX_FIELDS or budget.spent:
            return
        sub = _ref(doc, raw_sub)
        out.append(f"  - `{prefix}{name}` {_kind(doc, sub, budget)}{' (required)' if name in req else ''}{_desc(sub)}")
        if depth < _MAX_DEPTH and (sub.get("properties") or sub.get("items") or sub.get("allOf")
                                   or isinstance(sub.get("additionalProperties"), dict)):
            _fields(doc, raw_sub, f"{prefix}{name}.", out, depth + 1, budget, expanding)
    extra = s.get("additionalProperties")
    if isinstance(extra, dict) and depth < _MAX_DEPTH:
        _fields(doc, extra, prefix + "<key>.", out, depth + 1, budget, expanding)


def render(doc: dict, budget: Budget | None = None) -> str:
    """Each operation of an OpenAPI document as text: method and URL, parameters, request body, response fields.
    One `budget` covers the whole document (§17.2643); when it runs out the operations rendered so far are kept."""
    budget = budget if budget is not None else Budget()
    servers = [str(s.get("url") or "") for s in doc.get("servers") or [] if isinstance(s, dict)]
    lines: list[str] = []
    for path, item in (doc.get("paths") or {}).items():
        if budget.spent:
            break
        if not isinstance(item, dict):
            continue
        shared = item.get("parameters") or []
        for method in _METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            lines.append(f"{method.upper()} {(servers[0] if servers else '')}{path}"
                         + (f" -- {op['summary']}" if op.get("summary") else ""))
            params = [_ref(doc, p) for p in [*shared, *(op.get("parameters") or [])][:_MAX_FIELDS]]
            if params:
                lines.append("Parameters:")
                for p in params:
                    lines.append(f"  - `{p.get('name')}` in {p.get('in')} {_kind(doc, p.get('schema') or {}, budget)}"
                                 f"{' (required)' if p.get('required') else ''}{_desc(p)}")
            body = _ref(doc, op.get("requestBody") or {})
            for ctype, media in (body.get("content") or {}).items():
                out: list[str] = []
                _fields(doc, (media or {}).get("schema") or {}, "", out, budget=budget)
                if out:
                    lines.append(f"Request body ({ctype}):")
                    lines += out
                break
            for code, resp in (op.get("responses") or {}).items():
                resp = _ref(doc, resp)
                if not str(code).startswith("2"):
                    continue
                for ctype, media in (resp.get("content") or {}).items():
                    out = []
                    _fields(doc, (media or {}).get("schema") or {}, "", out, budget=budget)
                    if out:
                        lines.append(f"Response {code} ({ctype}) fields:")
                        lines += out
                    break
            lines.append("")
    return "\n".join(lines).strip()


def _script_blocks(page_html: str):
    """`(attrs, body)` of each `<script …>…</script>` in one forward pass (§17.2644).

    The old `<script\\b([^>]*)>(.*?)</script>` regex re-scanned to the end of the page from every unclosed
    `<script`: quadratic (a 160 KB page of unclosed tags took 25 s; the 5 MB fetch cap, hours). Here each
    opener's closer is searched for once, forward; when there is none no later block can close either, so the
    scan stops. Every character is examined a bounded number of times, and at most `_MAX_SCRIPT_BLOCKS` are
    returned."""
    pos, n = 0, 0
    while n < _MAX_SCRIPT_BLOCKS:
        m = _SCRIPT_OPEN_RE.search(page_html, pos)
        if m is None:
            return
        gt = page_html.find(">", m.end())
        if gt < 0:
            return
        close = _SCRIPT_CLOSE_RE.search(page_html, gt + 1)
        if close is None:
            return
        n += 1
        yield page_html[m.end():gt], page_html[gt + 1:close.start()]
        pos = close.end()


def embedded_openapi_text(page_html: str, limit: int = 20000) -> str:
    """The OpenAPI documents a page embeds in its JSON `<script>` blocks, rendered (`render`); "" when there are none."""
    if not page_html or ('"openapi"' not in page_html and "&quot;openapi&quot;" not in page_html
                         and '"swagger"' not in page_html):
        return ""
    found: list[dict] = []
    try:
        for attrs, body in _script_blocks(page_html):
            body = body.strip()
            blobs = [body] if _JSONISH_RE.search(attrs) or attrs.strip().startswith('id="__NEXT_DATA__"') else []
            blobs += [_html.unescape(d) for d in _DATA_JSON_RE.findall(attrs)]
            for blob in blobs:
                if "openapi" not in blob and "swagger" not in blob:
                    continue
                try:
                    _docs(json.loads(blob), found)
                except (ValueError, RecursionError):
                    continue
        rendered = []
        for d in found:
            try:
                rendered.append(render(d))
            except RecursionError:      # §17.2643 — one hostile document blanks only itself
                continue
        text = "\n\n".join(t for t in rendered if t)
    except Exception:
        return ""
    return text[:limit]
