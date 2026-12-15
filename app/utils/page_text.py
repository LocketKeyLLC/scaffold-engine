"""§17.2930 — a fetched page as text: the pure extraction every fetched research page goes through.

`extract_text_and_date` (trafilatura's text and date, a JSON / XML / data-file outline, a page's embedded OpenAPI
document), `title_of` and `plain_text` import nothing from `app` but `app.utils.html_extract` and
`app.utils.openapi_embedded`, so `app.utils.page_extract` can run them in a long-lived child process and kill it at a
deadline. Measured (2026-12-14, dev image): trafilatura alone took 182 s on a 5 MB page of plain `<p>` paragraphs and
26 s on 4.4 MB of small tables -- inside the 5 MB fetch cap, no hostile structure needed -- so no node budget bounds
this work, and a thread running it cannot be stopped.
"""
from __future__ import annotations

import json
import re
from collections import Counter

# §17.2029 — the head a fetched PDF's text starts with; `_non_html_text` reads a body carrying it whole.
PDF_TEXT_HEAD = "PDF document, "
_PDF_TEXT_HEAD_RE = re.compile(r"PDF document, \d+ pages?, read with \w+; its text:\n")


def is_pdf_text(body: str) -> bool:
    """§17.2029 — True for the text `_fetch_url_bounded` made of a PDF."""
    return bool(_PDF_TEXT_HEAD_RE.match(body or ""))



def _json_outline(v, path: str = "", depth: int = 0, out: list[str] | None = None) -> list[str]:
    """§17.1947 — a JSON document as the fields it has: `filings.recent.accessionNumber: list of str, e.g.
    "0000320193-25-000079"` -- one line per key, a list read by its first item, a value cut short."""
    out = [] if out is None else out
    if len(out) >= 400 or depth > 6:
        return out
    if isinstance(v, dict):
        for k, x in list(v.items())[:80]:
            _json_outline(x, f"{path}.{k}" if path else str(k), depth + 1, out)
    elif isinstance(v, list):
        first = v[0] if v else None
        if isinstance(first, (dict, list)):
            _json_outline(first, f"{path}[]", depth + 1, out)
        else:
            kind = type(first).__name__ if v else "empty"
            out.append(f"{path}: list of {kind}" + (f", e.g. {str(first)[:80]!r}" if v else ""))
    else:
        out.append(f"{path}: {type(v).__name__}, e.g. {str(v)[:80]!r}")
    return out


def _xml_outline(el, path: str = "", depth: int = 0, out: list[str] | None = None,
                 seen: set[str] | None = None, many: bool = False) -> list[str]:
    """§17.1975 — an XML document as the elements it has, like `_json_outline`: `informationTable.infoTable[].cusip:
    e.g. '02005N100'` -- one line per element path, namespaces dropped, a repeated element read by its first item, an
    attribute as `@name`."""
    out = [] if out is None else out
    seen = set() if seen is None else seen
    if len(out) >= 400 or depth > 8:
        return out
    name = str(el.tag).rsplit("}", 1)[-1]
    here = (f"{path}.{name}" if path else name) + ("[]" if many else "")
    for k, v in list(el.attrib.items())[:20]:
        at = f"{here}@{str(k).rsplit('}', 1)[-1]}"
        if at not in seen:
            seen.add(at)
            out.append(f"{at}: e.g. {str(v)[:80]!r}")
    kids = list(el)
    if not kids:
        if here not in seen:
            seen.add(here)
            out.append(f"{here}: e.g. {(el.text or '').strip()[:80]!r}")
        return out
    tags = Counter(str(k.tag) for k in kids)                           # §17.2931 one count pass, not one per tag
    done: set[str] = set()
    for k in kids:
        if len(out) >= 400:
            break
        if str(k.tag) in done:
            continue                                                   # a repeated element: its first item
        done.add(str(k.tag))
        _xml_outline(k, here, depth + 1, out, seen, many=tags[str(k.tag)] > 1)
    return out


def _xml_text(body: str) -> str | None:
    """§17.1975 — an XML body that is not an HTML page, as its element outline; None for HTML or what does not parse.
    Live (2026-11-21): a real 13F information table (`Archives/edgar/data/…/….xml`) loaded through the engine's fetch
    and trafilatura kept the values and dropped every tag -- `ALLY FINL INC / COM / 02005N100`, no `nameOfIssuer`."""
    if re.search(r"<!doctype\s+html|<html[\s>]", body[:2000], re.I):
        return None
    import defusedxml.ElementTree as _det                              # untrusted XML (XXE / entity expansion)
    try:
        root = _det.fromstring(body.lstrip().encode("utf-8"))
    except Exception:
        return None
    lines = _xml_outline(root)
    tags = Counter(str(k.tag) for k in root)                           # §17.2931 one count pass, not one per tag
    reps = ", ".join(f"{t.rsplit('}', 1)[-1]} ×{n}" for t, n in tags.items() if n > 1)
    ns = str(root.tag)[1:].split("}", 1)[0] if str(root.tag).startswith("{") else ""
    return (f"XML document `{str(root.tag).rsplit('}', 1)[-1]}`" + (f", namespace `{ns}`" if ns else "")
            + (f" ({reps})" if reps else "")
            + "; its elements (a repeated element read by its first item):\n" + "\n".join(lines))


def _non_html_text(body: str) -> str | None:
    """§17.1947 — a body that is not HTML, as text the research can read: a JSON document as its field outline, plain
    text (a pipe-delimited file, a CSV) as its first lines. None for HTML. Live (5b4880c0, 2026-11-19): the SEC's own
    submissions JSON (`data.sec.gov/submissions/CIK….json`, the field names three audit lines called UNVERIFIED) and
    FINRA's daily short-sale file (`Date|Symbol|ShortVolume|…`) both loaded and both came back empty -- trafilatura
    extracts HTML only."""
    if is_pdf_text(body):
        return body                                                    # §17.2029 a PDF's text, read whole
    head = body.lstrip()[:1]
    if head == "<":
        return _xml_text(body)                                         # §17.1975 an XML document; HTML stays None
    if body.lstrip().startswith("%PDF"):
        return None
    sample = body[:4000]
    if sample and sum(1 for ch in sample if not ch.isprintable() and ch not in "\r\n\t") > len(sample) // 20:
        return None                                                    # a binary body read as text
    if head in "{[":
        try:
            doc = json.loads(body)
        except (ValueError, RecursionError):                           # §17.2931 a 2 MB `[[[…` nests too deep
            return None
        return "JSON document; its fields (a list read by its first item):\n" + "\n".join(_json_outline(doc))
    lines = body.splitlines()
    if not lines:
        return None
    shown = lines[:40]
    return (f"Plain-text file, {len(lines)} lines; the first {len(shown)}:\n" + "\n".join(x[:300] for x in shown))


def extract_text_and_date(html: str) -> tuple[str, str]:
    """Body text plus the page's declared publication date (§17.1027) -- trafilatura parses the tree once per call,
    so the metadata pass is a second parse. §17.2930: the engine runs it through `page_extract.run_extract("page",
    …)`, which bounds it by wall clock in a killable child; this function itself is bounded only by the fetch cap."""
    if (plain := _non_html_text(html)) is not None:                  # §17.1947 a JSON document, a data file
        return plain, ""
    from app.utils.html_extract import extract_text, extract_metadata  # §17.1442 — one parse at a time
    text_out = extract_text(html, output_format="txt", with_metadata=False)
    # §17.1929 — an API reference page's endpoint as its embedded OpenAPI document states it (method, path, parameters,
    # body and response fields): text extraction keeps only the summary line of such a page
    from app.utils.openapi_embedded import SECTION_HEAD, embedded_openapi_text
    api = embedded_openapi_text(html)
    if api:
        text_out = (text_out or "").rstrip() + "\n\n" + SECTION_HEAD + api
    date = ""
    if text_out:
        try:
            md = extract_metadata(html)
            date = str(getattr(md, "date", "") or "") if md else ""
        except Exception:
            date = ""
    return text_out or "", date




def title_of(html: str) -> str:
    """The page's title as trafilatura's metadata states it; "" when it states none."""
    from app.utils.html_extract import extract_metadata
    md = extract_metadata(html)
    return str(getattr(md, "title", "") or "") if md else ""


def plain_text(html: str) -> str:
    """trafilatura's text of the page and nothing else; "" when it keeps nothing."""
    from app.utils.html_extract import extract_text
    return extract_text(html, output_format="txt", with_metadata=False) or ""
