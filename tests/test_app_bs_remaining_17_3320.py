"""§17.3320–3329 — the last ruff B/S findings in app/ + pipelines/, judged on their data flow.

Real defects, each with a test that fails on the old code:
- §17.3320: four XML parse sites (SEC Form 4 and 13F filings, a model-drafted SVG) used ``xml.etree`` on untrusted
  text, which expands every entity a document declares (the "billion laughs"); and the arXiv feed parser already used
  defusedxml but caught only ``ParseError``, so a refused document escaped as ``EntitiesForbidden``. One chokepoint,
  ``app.utils.safe_xml.fromstring``, refuses and reports the refusal as ``ParseError``.
- §17.3327: ``Settings.sync_database_url`` validated its input with ``assert`` (gone under ``python -O``).
- §17.3325: ``bash -n`` ran as a bare ``bash`` (PATH lookup); one helper resolves it and the three sites share it.
"""
from __future__ import annotations

import subprocess
import sys
import xml.etree.ElementTree as StdET

import pytest

from app.modules import engine_source as es
from app.modules import paper_13f_holdings_ingestion as f13
from app.modules import paper_edgar_form_4_ingestion as f4
from app.utils import forum_ingest, safe_xml

# An internal entity: stdlib expands it into the text; defusedxml refuses the declaration.
ENTITY_DTD = '<!DOCTYPE r [<!ENTITY a "AAPL">]>'
LAUGHS = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
          + "".join(f'<!ENTITY lol{i} "{("&lol" + (str(i - 1) if i > 1 else "") + ";") * 10}">' for i in range(1, 6))
          + ']><lolz>&lol5;</lolz>')

FORM4 = ('<ownershipDocument><issuer><issuerTradingSymbol>{sym}</issuerTradingSymbol></issuer>'
         '<nonDerivativeTable><nonDerivativeTransaction><transactionCoding><transactionCode>P</transactionCode>'
         '</transactionCoding></nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>')
F13 = ('<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">'
       '<infoTable><nameOfIssuer>{name}</nameOfIssuer><cusip>037833100</cusip><value>1</value></infoTable>'
       '</informationTable>')
ATOM = ('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>{t}</title><summary>s</summary>'
        '<id>http://arxiv.org/abs/2310.00001v1</id></entry></feed>')


def test_the_stdlib_parser_expands_what_the_safe_parser_refuses():
    """The defect, shown on the stdlib itself: the old call sites' parser builds the declared expansion."""
    assert StdET.fromstring(LAUGHS).text == "lol" * 10 ** 5  # noqa: S314 — the old parser, shown expanding the payload on purpose
    assert StdET.fromstring(ENTITY_DTD + "<r>&a;</r>").text == "AAPL"  # noqa: S314 — the old parser, shown expanding the payload on purpose
    for bad in (LAUGHS, ENTITY_DTD + "<r>&a;</r>",
                '<!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><r>&x;</r>'):
        with pytest.raises(safe_xml.ParseError, match="refused"):
            safe_xml.fromstring(bad)
    assert safe_xml.fromstring("<r>ok</r>").text == "ok"                    # plain XML still parses
    assert safe_xml.fromstring(b"<r><c/><c/></r>").findall("c").__len__() == 2


def test_a_form_4_filing_that_declares_an_entity_is_refused_and_a_plain_one_parses():
    plain, bomb = FORM4.format(sym="AAPL"), ENTITY_DTD.replace(" r ", " ownershipDocument ") + FORM4.format(sym="&a;")
    assert f4._parse_form4_xml(plain)["ticker"] == "AAPL" and f4._is_ownership_document(plain)
    assert f4._parse_form4_xml(bomb) == {}               # old: {"ticker": "AAPL", ...} from the expanded entity
    assert f4._is_ownership_document(bomb) is False


def test_a_13f_table_that_declares_an_entity_is_refused_and_a_plain_one_parses():
    plain = F13.format(name="APPLE INC")
    bomb = ENTITY_DTD.replace(" r ", " informationTable ") + F13.format(name="&a;")
    assert len(f13._parse_13f_xml(plain)) == 1
    assert f13._is_information_table_xml(plain) is True
    assert f13._parse_13f_xml(bomb) == []                # old: one holding named from the expanded entity
    assert f13._is_information_table_xml(bomb) is False


def test_an_arxiv_feed_that_declares_an_entity_is_refused_not_raised():
    """Old: defusedxml raised EntitiesForbidden, which `except ET.ParseError` did not catch."""
    assert len(forum_ingest._parse_arxiv_atom(ATOM.format(t="Paper"), 5)) == 1
    assert forum_ingest._parse_arxiv_atom(ENTITY_DTD.replace(" r ", " feed ") + ATOM.format(t="&a;"), 5) == []


def test_a_drafted_svg_that_declares_an_entity_is_a_finding():
    def out(svg: str) -> str:
        return f"Here.\n\n```svg\n<!-- app/static/paper/logo.svg -->\n{svg}\n```\n"
    good = '<svg xmlns="http://www.w3.org/2000/svg"><text>hi</text></svg>'
    bomb = LAUGHS.replace("<?xml version=\"1.0\"?>", "").replace("lolz>", "svg>")
    assert es.static_file_findings(out(good), {}) == []
    found = es.static_file_findings(out(bomb), {})
    assert any("not well-formed SVG" in f and "refused" in f for f in found), found   # old: [] (expanded silently)


def test_sync_database_url_refuses_a_wrong_driver_with_a_real_exception():
    from app.config import Settings
    ok = Settings(database_url="postgresql+asyncpg://u:pw@db:5432/x")  # noqa: S106 — a made-up DSN password
    assert ok.sync_database_url == "postgresql+psycopg2://u:pw@db:5432/x"
    bad = Settings(database_url="mysql://u:pw@db/x")  # noqa: S106 — a made-up DSN password
    with pytest.raises(ValueError, match="must start with"):             # old: AssertionError, and nothing under -O
        _ = bad.sync_database_url


def test_sync_database_url_still_refuses_under_python_O():
    code = ("from app.config import Settings\n"
            "try:\n    Settings(database_url='mysql://u@db/x').sync_database_url\n"
            "except ValueError:\n    print('refused')\n")
    r = subprocess.run([sys.executable, "-O", "-c", code], capture_output=True, text=True, timeout=60)  # noqa: S603 — this interpreter, fixed program
    assert r.stdout.strip() == "refused", r.stderr[-400:]


def test_bash_is_asked_by_its_absolute_path_and_every_site_shares_the_helper(monkeypatch):
    from app.modules import supervised_runs as sr
    seen = []
    real = subprocess.run

    def spy(argv, *a, **kw):
        seen.append(argv[0])
        return real(argv, *a, **kw)
    monkeypatch.setattr(subprocess, "run", spy)
    good, bad = sr.bash_syntax("echo hi\n"), sr.bash_syntax("if then fi (\n")
    assert good.returncode == 0 and bad.returncode != 0 and isinstance(bad.stderr, str) and bad.stderr
    assert sr._bash_compiles("echo ok") is True and sr._bash_compiles("echo 'open") is False
    assert seen and all(a.startswith("/") and a.endswith("/bash") for a in seen), seen
    monkeypatch.setattr("shutil.which", lambda _name: None)
    with pytest.raises(FileNotFoundError):
        sr.bash_syntax("echo hi")
    assert sr._bash_compiles("echo 'open") is True                         # no bash to ask: judged by shape
    src = open(sr.__file__).read()
    assert '["bash", "-n"]' not in src                                    # no site keeps its own bare-name call


def test_the_risk_universe_still_holds_the_deduplicated_ticker():
    from app.modules import paper_risk_control_module as rc
    sets = [v for v in vars(rc).values() if isinstance(v, frozenset) and "WEC" in v]
    assert sets and all("PNW" in s and "OGE" in s for s in sets)
