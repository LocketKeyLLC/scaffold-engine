"""§17.3260 — the S608 audit of app/ and pipelines/: every query whose text varies is built from code constants, a
closed allow-list, or a checked identifier, and every suppression says why.

The 108 ruff S608 findings were each traced to their source (the PR body holds the table). None carried request,
model, job, file or web text into SQL; the names that could vary are now CHECKED where they are used instead of
promised in a docstring: ``authz.owner_filter`` (``OWNER_COLUMNS``), ``authz.assert_visible`` (``VISIBLE_TABLES``),
and the table names a job's model-written revision declares (``sql_safe.ident`` in ``engine_plan.answer_unmet``).
"""
from __future__ import annotations

import importlib.util
import re
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from app import authz
from app.authz import Principal, assert_visible, owner_filter
from app.utils.sql_safe import ident, one_of

ROOT = Path(__file__).resolve().parent.parent
HOSTILE = [
    "x'; DROP TABLE jobs; --",
    'jobs"; DROP TABLE jobs; --',
    "owner = owner OR 1=1 --",
    "jobs j",
    "public.jobs",
    "",
    "1jobs",
]
ALICE = Principal(identity="alice", role="user")
ADMIN = Principal(identity="admin", role="admin")


@pytest.mark.parametrize("name", HOSTILE)
def test_ident_refuses_anything_that_is_not_a_plain_identifier(name):
    with pytest.raises(ValueError):
        ident(name)


def test_ident_quotes_plain_names_and_one_of_keeps_a_closed_set():
    assert [ident(n) for n in ("jobs", "paper_fill", "_t2")] == ['"jobs"', '"paper_fill"', '"_t2"']
    assert one_of("owner", {"owner", "j.owner"}) == "owner"
    with pytest.raises(ValueError):
        one_of("owner; DROP TABLE jobs", {"owner", "j.owner"})


@pytest.mark.parametrize("who", [ALICE, ADMIN])
@pytest.mark.parametrize("column", HOSTILE)
def test_owner_filter_refuses_a_column_outside_the_allow_list_for_every_caller(who, column):
    with pytest.raises(ValueError):
        owner_filter(who, column=column)


@pytest.mark.parametrize("param", HOSTILE)
def test_owner_filter_refuses_a_bind_name_that_is_not_an_identifier(param):
    with pytest.raises(ValueError):
        owner_filter(ALICE, param=param)


def test_owner_filter_still_scopes_by_each_allowed_column():
    got = [owner_filter(ALICE, column=c) for c in sorted(authz.OWNER_COLUMNS)]
    assert got == [(" AND j.owner = :principal_owner", {"principal_owner": "alice"}),
                   (" AND owner = :principal_owner", {"principal_owner": "alice"})]
    assert owner_filter(ADMIN, column="j.owner") == ("", {})


@pytest.mark.parametrize("who", [ALICE, ADMIN])
@pytest.mark.parametrize("target", [
    {"table": "jobs; DROP TABLE jobs; --"},
    {"table": "api_keys"},                           # a real table, but not one whose owner this check reads
    {"id_col": "id OR 1=1"},
    {"owner_col": "(SELECT key_hash FROM api_keys LIMIT 1)"},
])
async def test_assert_visible_refuses_a_target_outside_the_allow_list_before_any_query(who, target):
    with pytest.raises(ValueError):
        await assert_visible(None, who, str(uuid.uuid4()), **target)  # type: ignore[arg-type]


@pytest.mark.integration
async def test_every_allowed_visibility_target_reads_its_owner_from_the_real_schema():
    """The allow-list names real columns: a missing row is a 404 (not a SQL error) for each target, and alice's own
    job is visible to her and hidden from bob."""
    from fastapi import HTTPException

    from app.database import async_session
    jid = str(uuid.uuid4())
    try:
        async with async_session() as db:
            for table, id_col, owner_col in sorted(authz.VISIBLE_TABLES):
                with pytest.raises(HTTPException) as e:
                    missing = 2_000_000_000 if table == "scheduled_jobs" else str(uuid.uuid4())   # serial id
                    await assert_visible(db, ALICE, missing, table=table, id_col=id_col, owner_col=owner_col)
                assert e.value.status_code == 404
            await db.execute(text("INSERT INTO jobs (id, title, status, owner) VALUES (:id, 't', 'pending', 'alice')"),
                             {"id": jid})
            await db.commit()
            await assert_visible(db, ALICE, jid)
            with pytest.raises(HTTPException):
                await assert_visible(db, Principal(identity="bob", role="user"), jid)
    finally:
        async with async_session() as db:
            await db.execute(text("DELETE FROM jobs WHERE id = :id"), {"id": jid})
            await db.commit()


def test_a_revision_table_name_reaches_sql_only_as_a_plain_identifier():
    """``answer_unmet`` counts the rows of each table a job's model-written revision creates."""
    from app.modules.engine_plan import job_tables
    rev = ('op.create_table("paper_fill", sa.Column("id"))\n'
           'op.create_table("x\\"; DROP TABLE jobs; --", sa.Column("id"))\n'
           "op.create_table('tablé', sa.Column('id'))\n")
    names = job_tables({"alembic/versions/0001_x.py": (rev, "")})
    assert "paper_fill" in names and not any(";" in n or '"' in n for n in names)
    assert ident("paper_fill") == '"paper_fill"'
    for n in names:
        if n != "paper_fill":
            with pytest.raises(ValueError):
                ident(n)


# ── the suppressions: every `noqa: S608` says why, and app/ + pipelines/ have no S608 slack left ─────────────────

_NOQA_RE = re.compile(r"#\s*noqa:\s*([A-Z0-9, ]*\bS608\b[A-Z0-9, ]*)(.*)$")


def bare_s608_noqas(source: str) -> list[int]:
    """Line numbers whose `# noqa: … S608` carries no reason after the codes."""
    out = []
    for i, line in enumerate(source.splitlines(), 1):
        m = _NOQA_RE.search(line)
        if m and len(m.group(2).strip(" —-:#")) < 3:
            out.append(i)
    return out


def test_the_bare_noqa_detector_hits_and_misses():
    src = ('q = f"SELECT {A}"  # noqa: S608\n'
           'q = f"SELECT {A}"  # noqa: S608 — code constant\n'
           'q = f"SELECT {A}"  # noqa: B023, S608 -\n'
           'q = f"SELECT {A}"  # noqa: S608 — sql_status_list allow-list  # §17.1\n'
           'x = 1  # noqa: S603\n')
    assert bare_s608_noqas(src) == [1, 3]


def test_every_s608_suppression_in_app_and_pipelines_names_its_reason():
    bare = {}
    count = 0
    for tree in ("app", "pipelines"):
        for p in sorted((ROOT / tree).rglob("*.py")):
            src = p.read_text(encoding="utf-8")
            count += len([ln for ln in src.splitlines() if _NOQA_RE.search(ln)])
            if hits := bare_s608_noqas(src):
                bare[str(p.relative_to(ROOT))] = hits
    assert count > 50, count                         # the audit's suppressions are where this test looks
    assert not bare, f"§17.3260: a `noqa: S608` must say why the text is safe: {bare}"


def test_the_ratchet_baseline_holds_no_s608_slack_for_app_or_pipelines():
    spec = importlib.util.spec_from_file_location("ruff_ratchet", ROOT / "scripts" / "ruff_ratchet.py")
    rr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rr)
    rows = [k for k in rr.load_baseline() if k.endswith("::S608") and k.startswith(("app/", "pipelines/"))]
    assert rows == []
