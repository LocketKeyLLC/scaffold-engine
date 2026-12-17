"""§17.3130–3132 — the console can show which engine it talks to, and the published eval scorecard has an API.

- GET /scorecard serves docs/scorecard.json as committed (validated against docs/scorecard.schema.json); 404 with a
  clear message when the build has no scorecard; 503 when the file is unreadable, off-schema, or its schema is gone.
- /auth/whoami reports the console build the engine serves (``ui_build``) so a tab loaded before a deploy can say so.
- The runtime image copies exactly the two scorecard files from docs/ (and the route resolves them where it copies).
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.authz import ADMIN_PRINCIPAL, require_admin
from app.config import settings
from app.main import app
from app.routers import auth_info
from app.routers import scorecard as sc
from app.version import UNKNOWN, served_ui_build

REPO = Path(__file__).resolve().parents[1]
_KEY = {"X-API-Key": settings.scaffold_api_key.get_secret_value()}
_REAL = REPO / "docs" / "scorecard.json"
_SCHEMA = REPO / "docs" / "scorecard.schema.json"


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def files(tmp_path, monkeypatch):
    """A scorecard + schema pair the route reads, starting as copies of the committed ones."""
    doc, schema = tmp_path / "scorecard.json", tmp_path / "scorecard.schema.json"
    doc.write_text(_REAL.read_text())
    schema.write_text(_SCHEMA.read_text())
    monkeypatch.setattr(sc, "SCORECARD_PATH", doc)
    monkeypatch.setattr(sc, "SCHEMA_PATH", schema)
    monkeypatch.setitem(sc._cache, "key", None)
    return doc, schema


def test_the_route_reads_the_files_where_the_image_puts_them():
    # app/routers/scorecard.py → /code/docs/… in the image; the repo's docs/ here
    assert sc.SCORECARD_PATH == _REAL and sc.SCHEMA_PATH == _SCHEMA


def test_a_keyed_caller_gets_the_committed_scorecard_and_a_keyless_one_does_not(client, files):
    r = client.get("/scorecard", headers=_KEY)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == json.loads(_REAL.read_text())
    # the real producer's shape: several suites, measured and not, with intervals and reasons
    statuses = {s["status"] for s in body["suites"]}
    assert statuses == {"measured", "not_measured"} and len(body["suites"]) > 1
    assert client.get("/scorecard").status_code == 401


def test_any_principal_may_read_it_not_only_an_admin():
    route = next(r for r in sc.router.routes if getattr(r, "path", None) == "/scorecard")

    def calls(dep):
        for d in dep.dependencies:
            yield d.call
            yield from calls(d)

    assert require_admin not in set(calls(route.dependant)) and not sc.router.dependencies
    assert list(route.methods) == ["GET"]


def test_no_scorecard_in_the_build_is_a_404_that_says_how_to_make_one(client, files):
    files[0].unlink()
    r = client.get("/scorecard", headers=_KEY)
    assert r.status_code == 404
    assert "make scorecard" in r.json()["detail"] and "docs/scorecard.json" in r.json()["detail"]


def test_a_missing_schema_fails_closed(client, files):
    files[1].unlink()
    r = client.get("/scorecard", headers=_KEY)
    assert r.status_code == 503 and "schema" in r.json()["detail"]


@pytest.mark.parametrize("tamper,where", [
    # a measured metric's interval bound turned into text — deep in the second metric of the first suite
    (lambda d: d["suites"][0]["metrics"][1]["ci"].__setitem__("low", "0.85"), "suites/0/metrics/1/ci"),
    # a suite status outside the vocabulary, on the LAST suite (not just the first element)
    (lambda d: d["suites"][-1].__setitem__("status", "sort_of"), "suites/{last}/status"),
    # an unknown top-level key
    (lambda d: d.__setitem__("extra", 1), "(top level)"),
])
def test_an_off_schema_scorecard_is_refused_with_where_it_broke(client, files, tamper, where):
    doc = json.loads(files[0].read_text())
    bad = copy.deepcopy(doc)
    tamper(bad)
    files[0].write_text(json.dumps(bad))
    r = client.get("/scorecard", headers=_KEY)
    assert r.status_code == 503, r.text
    assert where.replace("{last}", str(len(doc["suites"]) - 1)) in r.json()["detail"]


def test_unreadable_json_is_a_503_and_a_fixed_file_is_served_again(client, files):
    assert client.get("/scorecard", headers=_KEY).status_code == 200  # warms the cache
    files[0].write_text("{not json")
    assert client.get("/scorecard", headers=_KEY).status_code == 503  # the cache keys on the file's stamp
    files[0].write_text(_REAL.read_text() + "\n")
    assert client.get("/scorecard", headers=_KEY).status_code == 200


def test_served_ui_build_reads_the_shipped_console_stamp(tmp_path):
    want = re.search(r'UI_BUILD\s*=\s*"([^"]+)"', (REPO / "app/ui/static/prefs.js").read_text()).group(1)
    assert served_ui_build() == want
    other = tmp_path / "prefs.js"
    other.write_text('export const UI_BUILD = "r9";\nexport const THEME_KEY = "x";\n')
    assert served_ui_build(other) == "r9"
    other.write_text("export const THEME_KEY = 'x';\n")
    assert served_ui_build(other) == UNKNOWN
    assert served_ui_build(tmp_path / "absent.js") == UNKNOWN


@pytest.mark.asyncio
async def test_whoami_carries_the_served_console_build_next_to_the_engine():
    out = await auth_info.whoami(principal=ADMIN_PRINCIPAL)
    assert out["ui_build"] == served_ui_build() != UNKNOWN
    assert set(out["engine"]) == {"version", "commit", "dirty"}


def _runtime_stage(dockerfile: str) -> str:
    m = re.search(r"^FROM [^\n]* AS runtime\n(.*?)^FROM ", dockerfile, re.S | re.M)
    assert m, "no runtime stage"
    return m.group(1)


@pytest.mark.skipif(not (REPO / "Dockerfile").exists() or not (REPO / ".dockerignore").exists(),
                    reason="host-only: Dockerfile / .dockerignore not mounted")
def test_the_runtime_image_copies_the_scorecard_and_its_schema_and_no_other_docs():
    stage = _runtime_stage((REPO / "Dockerfile").read_text())
    docs_copies = [ln for ln in stage.splitlines() if ln.startswith("COPY") and " docs/" in ln]
    assert len(docs_copies) == 1, docs_copies
    srcs = docs_copies[0].split()[2:-1]
    assert sorted(srcs) == ["docs/scorecard.json", "docs/scorecard.schema.json"]
    assert docs_copies[0].split()[-1] == "/code/docs/"
    # the build context keeps them (a .dockerignore line for docs/ would empty the COPY)
    ignored = (REPO / ".dockerignore").read_text().splitlines()
    assert not any(ln.strip().rstrip("/") in {"docs", "docs/*", "docs/scorecard.json"} for ln in ignored)
