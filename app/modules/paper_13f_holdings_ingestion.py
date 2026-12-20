# app/modules/paper_13f_holdings_ingestion.py
"""SEC EDGAR 13F holdings ingestion for the scaffold engine.

Fetches SEC submissions JSON for a CIK, finds 13F-HR and 13F-HR/A
filings, reads the filing's index.json to locate the information-table
XML document, downloads it, parses each holding, and writes one
``ingested_item`` row per holding with ``source='sec_edgar'``.

Polite rate limiting: SEC's fair-access guidance is 10 requests per
second; we stay well under that with a 0.5s minimum inter-request delay.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Iterable, Optional
import xml.etree.ElementTree as ET

from sqlalchemy import text

from app.modules.runner_secrets import values_for
from app.utils import safe_xml

logger = logging.getLogger("scaffold")

# Fixed values that must never change at runtime (module constants).
SUBMISSIONS_BASE = "https://data.sec.gov/submissions"
SUBMISSIONS_URL_TEMPLATE = SUBMISSIONS_BASE + "/CIK{}.json"
ARCHIVES_BASE = "https://www.sec.gov/Archives/edgar/data"
INDEX_URL_TEMPLATE = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/index.json"
RATE_LIMIT_SECONDS = 0.5  # well under SEC's 10 req/s limit
SEC_USER_AGENT_SECRET = "SEC_CONTACT_EMAIL"  # noqa: S105 — the NAME of a secret, not its value
SEC_USER_AGENT_TEMPLATE = "PaperTradingScaffold Research {email}"
FORM_13F_TYPES = frozenset({"13F-HR", "13F-HR/A"})
XML_NAMESPACE = "http://www.sec.gov/edgar/document/thirteenf/informationtable"

# The 13F cover page is never the information table, whatever folder
# prefix EDGAR's submissions JSON reports it under.
COVER_PAGE_FILENAME = "primary_doc.xml"
INFORMATION_TABLE_LOCAL_NAME = "informationTable"


def _parse_edgar_date(value: str | None) -> datetime | None:
    """Parse an EDGAR date string (``YYYY-MM-DD`` or ISO-8601) into a tz-aware datetime."""
    if not value:
        return None
    try:
        if "T" in value:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        logger.warning("Could not parse EDGAR date: %r", value)
        return None


def _column_rows(columns: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows from EDGAR's column layout (``{"form": [...], "accessionNumber": [...], ...}``, one index per filing)."""
    forms = columns.get("form")
    if not isinstance(forms, list):
        return []
    return [
        {key: (values[i] if isinstance(values, list) and i < len(values) else None) for key, values in columns.items()}
        for i in range(len(forms))
    ]


def _iter_recent_rows(payload: Any) -> Iterable[dict[str, Any]]:
    """Yield recent filing rows from either ``filings.recent`` or a bare ``recent``.

    §17.2041 -- EDGAR writes ``filings.recent`` and each older page as COLUMNS (parallel arrays, as
    paper_edgar_form_4_ingestion reads them), so a real filer yielded no row at all; a list of rows is still read."""
    if not isinstance(payload, dict):
        return
    filings = payload.get("filings")
    candidates = [filings.get("recent")] if isinstance(filings, dict) else []
    candidates.append(payload.get("recent"))
    candidates.append(payload if "form" in payload else None)  # an older page is the columns themselves
    for recent in candidates:
        if isinstance(recent, list):
            yield from recent
        elif isinstance(recent, dict):
            yield from _column_rows(recent)


def _find_13f_hr_rows(payload: Any) -> list[dict[str, Any]]:
    """Return 13F-HR / 13F-HR/A rows that have the fields we need."""
    rows: list[dict[str, Any]] = []
    for entry in _iter_recent_rows(payload):
        if not isinstance(entry, dict):
            continue
        form = entry.get("form")
        if form not in FORM_13F_TYPES:
            continue
        accession = entry.get("accessionNumber")
        filing_date = entry.get("filingDate")
        primary = entry.get("primaryDocument")
        if not accession or not filing_date or not primary:
            continue
        rows.append(
            {
                "form": form,
                "accessionNumber": accession,
                "filingDate": filing_date,
                "primaryDocument": primary,
            }
        )
    return rows


def _archive_cik(cik: str | int) -> str:
    """§17.2167 — the CIK as EDGAR's Archives paths spell it: no leading zeros (``0001067983`` -> ``1067983``).

    The submissions API wants the 10-digit zero-padded CIK and the lab's filer list holds it that way; the Archives
    URLs reused it, SEC answered 301 to the padded path, the lab's client does not follow redirects, and the 13F part
    failed every week -- 0 rows ever."""
    return str(int(str(cik).strip()))


def _submissions_cik(cik: str | int) -> str:
    """The CIK as the submissions API spells it: 10 digits, zero-padded."""
    return _archive_cik(cik).zfill(10)


def _build_archive_url(cik: str, accession: str, document: str) -> str:
    """Build the per-filing archive URL for a document."""
    accession_no_dashes = accession.replace("-", "")
    return f"{ARCHIVES_BASE}/{_archive_cik(cik)}/{accession_no_dashes}/{document}"


def _build_index_url(cik: str, accession: str) -> str:
    """Build the URL of a filing's index.json."""
    accession_no_dashes = accession.replace("-", "")
    return INDEX_URL_TEMPLATE.format(cik=_archive_cik(cik), accession=accession_no_dashes)


def _document_basename(name: str) -> str:
    """Return the last path segment of an EDGAR document name, lower-cased.

    EDGAR's submissions JSON reports a 13F cover page with a folder prefix
    (``xslForm13F_X01/primary_doc.xml``) while the same filing's index.json
    lists the bare name (``primary_doc.xml``), so names are compared by
    their last path segment only.
    """
    return name.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()


def _local_name(tag: str) -> str:
    """Return an element tag without its ``{namespace}`` prefix."""
    if tag.startswith("{") and "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _is_information_table_xml(content: bytes | str) -> bool:
    """True when ``content`` parses and its root element is an informationTable."""
    if isinstance(content, str):
        content = content.encode("utf-8")
    if not content:
        return False
    try:
        root = safe_xml.fromstring(content)   # §17.3320 — a filing is untrusted XML
    except ET.ParseError:
        return False
    return _local_name(root.tag) == INFORMATION_TABLE_LOCAL_NAME


def _information_table_candidates(
    items: list[Any], primary_document: str
) -> list[str]:
    """Return the index's ``.xml`` names that are neither the cover page nor the primary document."""
    primary_basename = _document_basename(primary_document)
    candidates: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        if not name.lower().endswith(".xml"):
            continue
        basename = _document_basename(name)
        if basename == primary_basename or basename == COVER_PAGE_FILENAME:
            continue
        candidates.append(name)
    return candidates


async def _rate_limited_request(
    client: Any, url: str, *, headers: dict[str, str] | None = None
) -> Any:
    """Sleep RATE_LIMIT_SECONDS, then GET ``url`` and raise on HTTP errors."""
    await asyncio.sleep(RATE_LIMIT_SECONDS)
    response = await client.get(url, headers=headers)
    response.raise_for_status()
    return response


async def _fetch_submissions(
    cik: str, client: Any, headers: dict[str, str]
) -> dict[str, Any]:
    """Fetch the base submissions JSON for a CIK."""
    url = SUBMISSIONS_URL_TEMPLATE.format(_submissions_cik(cik))
    response = await _rate_limited_request(client, url, headers=headers)
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"Unexpected submissions payload for CIK {cik}: {type(data)!r}")
    return data


async def _fetch_additional_rows(
    cik: str,
    client: Any,
    headers: dict[str, str],
    initial_payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """Collect 13F rows from the base payload and any additional files array."""
    rows = _find_13f_hr_rows(initial_payload)
    seen = {(r["accessionNumber"], r["primaryDocument"]) for r in rows}

    filings = initial_payload.get("filings", {})
    files = filings.get("files", []) if isinstance(filings, dict) else []
    if not isinstance(files, list):
        return rows

    for file_info in files:
        if not isinstance(file_info, dict):
            continue
        url = file_info.get("url") or file_info.get("name")
        if not url:
            continue
        # §17.2041 -- EDGAR lists the older pages by file name only
        # ("CIK0001067983-submissions-001.json"); they live beside the base
        # submissions JSON. Requested as-is, every filer with paged history failed.
        if not str(url).startswith("http"):
            url = f"{SUBMISSIONS_BASE}/{url}"
        response = await _rate_limited_request(client, url, headers=headers)
        data = response.json()
        for row in _find_13f_hr_rows(data):
            key = (row["accessionNumber"], row["primaryDocument"])
            if key not in seen:
                rows.append(row)
                seen.add(key)
    return rows


def _voting_text(voting_el: ET.Element, tag: str) -> str | None:
    el = voting_el.find(tag, {"t": XML_NAMESPACE})
    if el is not None and el.text:
        return el.text.strip()
    return None


def _parse_13f_xml(content: bytes | str) -> list[dict[str, Any]]:
    """Parse post-2021 13F XML into a list of holding dicts."""
    if isinstance(content, str):
        content = content.encode("utf-8")
    try:
        root = safe_xml.fromstring(content)   # §17.3320 — a filing is untrusted XML
    except ET.ParseError as exc:
        logger.warning("Malformed 13F XML: %s", exc)
        return []

    ns = {"t": XML_NAMESPACE}
    holdings: list[dict[str, Any]] = []
    for info in root.findall(".//t:infoTable", ns):
        def txt(path: str, info: ET.Element = info) -> str | None:
            el = info.find(path, ns)
            if el is not None and el.text:
                return el.text.strip()
            return None

        name = txt("t:nameOfIssuer")
        title = txt("t:titleOfClass")
        cusip = txt("t:cusip")
        value = txt("t:value")
        shares = None
        shrs_or_prn = info.find("t:shrsOrPrnAmt", ns)
        if shrs_or_prn is not None:
            ssh = shrs_or_prn.find("t:sshPrnamt", ns)
            if ssh is not None and ssh.text:
                shares = ssh.text.strip()
        ssh_type = txt("t:sshPrnamtType")
        put_call = txt("t:putCall")
        discretion = txt("t:investmentDiscretion")
        voting = info.find("t:votingAuthority", ns)
        sole = shared = none = None
        if voting is not None:
            sole = _voting_text(voting, "t:Sole")
            shared = _voting_text(voting, "t:Shared")
            none = _voting_text(voting, "t:None")

        if not name and not cusip:
            continue
        holdings.append(
            {
                "nameOfIssuer": name,
                "titleOfClass": title,
                "cusip": cusip,
                "value": value,
                "shares": shares,
                "sshPrnamtType": ssh_type,
                "putCall": put_call,
                "investmentDiscretion": discretion,
                "votingAuthority": {
                    "Sole": sole,
                    "Shared": shared,
                    "None": none,
                },
                "ticker": None,
            }
        )
    return holdings


#: §17.2675 — words that differ between a 13F issuer name ("APPLE INC") and SEC's company title ("Apple Inc.")
_ISSUER_NOISE = frozenset({"INC", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "PLC", "NV", "SA", "AG",
                           "LP", "THE", "DEL", "NEW", "COM", "CL", "A", "B", "C"})


def normalize_issuer(name: Optional[str]) -> str:
    """§17.2675 — an issuer name in a comparable form: upper case, punctuation and corporate suffixes dropped."""
    cleaned = re.sub(r"[^A-Z0-9 ]+", " ", str(name or "").upper().replace("&", " AND "))
    return " ".join(w for w in cleaned.split() if w not in _ISSUER_NOISE)


def issuer_tickers(titles: dict[str, str]) -> dict[str, str]:
    """§17.2675 — normalized issuer name -> ticker from ``{ticker: SEC company title}``; a name two tickers share
    (Alphabet's GOOG/GOOGL) is left out -- an ambiguous holding gets no ticker rather than a guessed one."""
    out: dict[str, str] = {}
    seen: dict[str, int] = {}
    for ticker, title in titles.items():
        key = normalize_issuer(title)
        if not key:
            continue
        seen[key] = seen.get(key, 0) + 1
        out[key] = ticker.upper()
    return {k: v for k, v in out.items() if seen[k] == 1}


async def _insert_holding(
    db: Any,
    *,
    source: str,
    external_id: str,
    published_ts: datetime,
    payload: dict[str, Any],
) -> bool:
    """Insert one ingested_item row, returning True if it was newly inserted."""
    result = await db.execute(
        text(
            """
            INSERT INTO ingested_item (source, external_id, published_ts, payload)
            VALUES (:source, :external_id, :published_ts, CAST(:payload AS json))
            ON CONFLICT (source, external_id) DO NOTHING
            RETURNING id
            """
        ),
        {
            "source": source,
            "external_id": external_id,
            "published_ts": published_ts,
            "payload": json.dumps(payload),
        },
    )
    row = result.fetchone()
    return row is not None


async def _fetch_information_table_file(
    cik: str,
    accession: str,
    primary_document: str,
    client: Any,
    headers: dict[str, str],
) -> str | None:
    """Fetch the filing's index.json and return the information-table XML file name.

    The cover page is recognised by the *last path segment* of
    ``primary_document`` (EDGAR reports ``xslForm13F_X01/primary_doc.xml``
    while index.json lists ``primary_doc.xml``) and by the fixed cover-page
    name itself, so it is never returned. When more than one other ``.xml``
    remains, each is downloaded and the one whose root element is
    ``informationTable`` wins — position and name in the listing do not
    matter.

    Returns ``None`` if the index is missing, malformed, or contains no
    suitable ``.xml`` file.
    """
    index_url = _build_index_url(cik, accession)
    response = await _rate_limited_request(client, index_url, headers=headers)
    try:
        index_data = response.json()
    except ValueError:
        logger.warning("Could not parse index.json for %s/%s", cik, accession)
        return None
    if not isinstance(index_data, dict):
        logger.warning("Unexpected index payload for %s/%s", cik, accession)
        return None

    directory = index_data.get("directory", {})
    items = directory.get("item", []) if isinstance(directory, dict) else []
    if not isinstance(items, list):
        return None

    candidates = _information_table_candidates(items, primary_document)
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    for name in candidates:
        url = _build_archive_url(cik, accession, name)
        try:
            candidate_response = await _rate_limited_request(
                client, url, headers=headers
            )
        except Exception as exc:  # one unreadable candidate must not abort the filing
            logger.warning(
                "Could not fetch candidate %s for %s/%s: %s", name, cik, accession, exc
            )
            continue
        if _is_information_table_xml(getattr(candidate_response, "content", b"")):
            return name

    logger.warning(
        "No informationTable XML among %d candidates for %s/%s (primary=%s)",
        len(candidates),
        cik,
        accession,
        primary_document,
    )
    return None


async def ingest_13f_holdings(cik: str, *, db, client, tickers: Optional[dict[str, str]] = None) -> int:
    """Fetch and record 13F holdings for one CIK.

    For each 13F filing, the function locates the information-table XML
    document via the filing's index.json and parses it. Returns the number
    of new ``ingested_item`` rows written.

    §17.2675 — ``tickers`` (normalized issuer name -> ticker, `issuer_tickers`): a holding whose issuer it names is
    stored with that ticker; the 13F table names a CUSIP and an issuer, never a ticker, so every holding was stored
    with ``ticker: None`` and none could become a signal. Options (``putCall`` set) get no ticker.
    """
    secrets = await values_for(db, [SEC_USER_AGENT_SECRET])
    contact_email = secrets.get(SEC_USER_AGENT_SECRET)
    if not contact_email:
        raise RuntimeError(
            f"Missing {SEC_USER_AGENT_SECRET} secret. "
            "Store it on the Machines page -> Secrets."
        )

    headers = {"User-Agent": SEC_USER_AGENT_TEMPLATE.format(email=contact_email)}
    initial = await _fetch_submissions(cik, client, headers)
    rows = await _fetch_additional_rows(cik, client, headers, initial)

    written = 0
    for row in rows:
        info_table_file = await _fetch_information_table_file(
            cik,
            row["accessionNumber"],
            row["primaryDocument"],
            client,
            headers,
        )
        if not info_table_file:
            logger.warning(
                "No information-table file found for accession %s (primary=%s)",
                row["accessionNumber"],
                row["primaryDocument"],
            )
            continue

        info_table_url = _build_archive_url(
            cik, row["accessionNumber"], info_table_file
        )
        response = await _rate_limited_request(client, info_table_url, headers=headers)
        content = response.content
        holdings = _parse_13f_xml(content)
        if not holdings:
            continue

        published_ts = _parse_edgar_date(row["filingDate"])
        if published_ts is None:
            continue

        for holding in holdings:
            external_id = (
                f"{row['accessionNumber']}:"
                f"{holding.get('cusip') or holding.get('nameOfIssuer') or 'unknown'}"
            )
            payload = {
                "accessionNumber": row["accessionNumber"],
                "form": row["form"],
                "filingDate": row["filingDate"],
                "primaryDocument": row["primaryDocument"],
                **holding,
            }
            if tickers and not holding.get("putCall"):
                payload["ticker"] = tickers.get(normalize_issuer(holding.get("nameOfIssuer")))
            inserted = await _insert_holding(
                db,
                source="sec_edgar",
                external_id=external_id,
                published_ts=published_ts,
                payload=payload,
            )
            if inserted:
                written += 1

    await db.commit()
    return written
