"""§17.2093 — a "are the keys stored?" step waits on the names IT is about, not every secret the job's code reads.

Live (job 5b4880c0 T10, 2026-11-30): the step's own text names exactly two secrets; §17.2083 added every secret the
JOB's code reads through `values_for`, so the paper trade was blocked on the forum-ingestion and filings secrets too
(read by other steps' code). The rule now:

  - the step's own text names secrets -> those names are the set; the code-read names are not added (nor read);
  - it names none -> the code-read names narrowed to the services its words name (`about_the_step`); none matched
    -> no names, and the step is asked as before (an empty reading is neither "met" nor a block on everything);
  - a parked frame's stored `names` is re-derived from the step text it carries on recheck and at boot, so a frame
    parked over-wide is narrowed (and resolves once the step's own names are stored).

Every name and id below is made up; names only -- the fake store never holds a value.
"""
from __future__ import annotations

import copy
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import decision_pause as dp
from app.modules import secret_questions as sq

_JOB = "00000000-0000-0000-0000-0000000020c0"
_OWN = ["PAPERDESK_KEY_ID", "PAPERDESK_SECRET_KEY"]
_OTHERS = ["FORUMFEED_CLIENT_ID", "FORUMFEED_CLIENT_SECRET", "FILINGS_CONTACT_EMAIL"]
_CODE = sorted(_OWN + _OTHERS)                                       # five names the job's code reads
_TEXT = ("The operator stores the keys only they hold on the engine's Machines page → Secrets, under the UPPER_SNAKE "
         "names this job's code reads (`values_for(db, [...])` in its client step). Answer when they are stored. "
         "The names: `PAPERDESK_KEY_ID`, `PAPERDESK_SECRET_KEY`.")
_STEP = {"node_key": "T10", "title": "Are the end-to-end paper trade keys stored in the engine's secrets?",
         "description": _TEXT, "prompt_template": _TEXT, "depends_on": ["T9", "DELIVER"], "execution_order": 10,
         "tool_config": None}
_NAMELESS = {**_STEP, "description": "Answer when they are stored.", "prompt_template": "Answer when they are stored."}


class _DB:
    """Answers by the SQL it is given; applies a frame redraw so a later read sees it. Names only."""

    def __init__(self, *, nodes=(), stored=(), jobs=None):
        self.nodes, self.stored, self.jobs = [dict(n) for n in nodes], set(stored), copy.deepcopy(jobs or {})
        self.writes: list[tuple[str, dict]] = []
        self.commit, self.rollback = AsyncMock(), AsyncMock()

    async def execute(self, stmt, params=None):
        sql, p = str(stmt), dict(params or {})
        res = MagicMock()
        res.rowcount = 1
        if "runner_secrets" in sql:
            res.all.return_value = [(n,) for n in p.get("ns") or [] if n in self.stored]
        elif "metadata->'decisions'" in sql and sql.lstrip().startswith("SELECT"):
            res.scalar.return_value = {}
        elif "FROM dag_nodes n" in sql:
            res.mappings.return_value.all.return_value = self.nodes
        elif "FOR UPDATE" in sql:
            res.mappings.return_value.first.return_value = self.jobs.get(p.get("jid"))
        elif "FROM jobs WHERE status" in sql:
            res.mappings.return_value.all.return_value = [
                {"id": j, "asked": v["metadata"].get("awaiting_decision")} for j, v in self.jobs.items()
                if v["status"] == p.get("st")]
        else:
            self.writes.append((sql, p))
            if "jsonb_set(metadata, '{awaiting_decision}'" in sql:
                self.jobs[p["jid"]]["metadata"]["awaiting_decision"].update(json.loads(p["patch"]))
        return res


def _code(names=_CODE):
    return patch.object(sq, "names_the_code_reads", AsyncMock(return_value=list(names)))


def _over_wide_frame(stored=()):
    """A block parked by the §17.2083 rule: every code-read name, the step's text carried alongside."""
    missing = [n for n in _CODE if n not in stored]
    block = sq.block_frame(_STEP, {"names": _CODE, "missing": missing, "stored": list(stored)})
    return {"status": "awaiting_decision", "metadata": {"awaiting_decision": {
        "node_key": "T10", "title": _STEP["title"], "description": _TEXT, "prompt_template": _TEXT,
        "depends_on": _STEP["depends_on"], "tool": "", "frame_id": "", **block}}}


# ── the pure rule ────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.smoke
def test_a_step_naming_two_waits_on_those_two_not_the_five_the_code_reads():
    assert sq.names_for(_STEP, _CODE) == _OWN


@pytest.mark.smoke
@pytest.mark.parametrize("title, want", [
    ("Has the operator stored the Forumfeed credentials?", ["FORUMFEED_CLIENT_ID", "FORUMFEED_CLIENT_SECRET"]),
    ("Are the Paperdesk and Filings keys stored in the engine's secrets?",
     ["FILINGS_CONTACT_EMAIL", "PAPERDESK_KEY_ID", "PAPERDESK_SECRET_KEY"]),
    ("Are the end-to-end paper trade keys stored in the engine's secrets?", []),   # names no service -> asked
    ("Are the API keys stored?", []),                                             # a generic word names none
])
def test_a_step_naming_none_is_narrowed_to_the_service_it_names_or_asked(title, want):
    node = {**_NAMELESS, "title": title}
    assert sq.names_for(node, _CODE + ["API_TOKEN"]) == want


@pytest.mark.smoke
def test_a_parked_blocks_own_question_and_detail_are_not_read_for_names():
    frame = _over_wide_frame()["metadata"]["awaiting_decision"]
    assert all(n in frame["detail"] for n in _OTHERS)                  # the old block's text carries them all
    assert sq.names_in_text(frame) == _OWN


# ── the pause ────────────────────────────────────────────────────────────────────────────────────────

async def test_the_two_stored_meet_the_step_with_the_other_three_missing():
    db = _DB(nodes=[_STEP], stored=_OWN)
    reads = AsyncMock(return_value=_CODE)
    with patch.object(sq, "names_the_code_reads", reads):
        got = await dp.pending_decision(db, _JOB)
    assert got is None
    done = [p for s, p in db.writes if "SET status = 'done'" in s]
    assert len(done) == 1 and done[0]["nk"] == "T10"
    assert all(n in done[0]["out"] for n in _OWN) and not any(n in done[0]["out"] for n in _OTHERS)
    reads.assert_not_awaited()                                         # the step names its own: the code is not read


async def test_with_none_stored_the_block_names_exactly_the_steps_two():
    db = _DB(nodes=[_STEP], stored=_OTHERS)
    with _code():
        got = await dp.pending_decision(db, _JOB)
    assert got["secrets"] == {"names": _OWN, "stored": [], "missing": _OWN}
    frame = sq.block_frame(got, got["secrets"])
    assert not any(n in frame["question"] + frame["detail"] for n in _OTHERS)


async def test_a_nameless_step_with_no_service_named_is_asked_not_blocked_on_everything():
    db = _DB(nodes=[_NAMELESS])
    with _code():
        got = await dp.pending_decision(db, _JOB)
    assert got["node_key"] == "T10" and "secrets" not in got


async def test_a_nameless_step_naming_a_service_waits_on_that_services_code_read_names():
    node = {**_NAMELESS, "title": "Has the operator stored the Forumfeed credentials?"}
    db = _DB(nodes=[node], stored=["FORUMFEED_CLIENT_ID"])
    with _code():
        got = await dp.pending_decision(db, _JOB)
    assert got["secrets"]["missing"] == ["FORUMFEED_CLIENT_SECRET"]
    assert got["secrets"]["names"] == ["FORUMFEED_CLIENT_ID", "FORUMFEED_CLIENT_SECRET"]


# ── a frame parked over-wide ─────────────────────────────────────────────────────────────────────────

async def test_boot_narrows_an_over_wide_parked_block_to_the_steps_two():
    db = _DB(jobs={_JOB: _over_wide_frame(stored=["FILINGS_CONTACT_EMAIL"])}, stored=["FILINGS_CONTACT_EMAIL"])
    with _code(), patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)) as tr:
        resumed = await dp.recheck_secret_waits(db, None)
    assert resumed == [] and tr.await_count == 0
    now = db.jobs[_JOB]["metadata"]["awaiting_decision"]
    assert now["names"] == _OWN and now["missing"] == _OWN
    assert not any(n in now["question"] + now["detail"] for n in _OTHERS)
    assert now["node_key"] == "T10" and now["description"] == _TEXT      # what the step is about is kept


async def test_an_over_wide_block_resolves_once_the_steps_two_are_stored():
    db = _DB(jobs={_JOB: _over_wide_frame()}, stored=_OWN)
    with _code(), patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)) as tr:
        resumed = await dp.recheck_secret_waits(db, "PAPERDESK_SECRET_KEY")
    assert resumed == [_JOB] and tr.await_args.kwargs["to"] == "executing"
    done = [p for s, p in db.writes if "SET status = 'done'" in s]
    assert len(done) == 1 and not any(n in done[0]["out"] for n in _OTHERS)


async def test_storing_a_name_the_step_is_not_about_does_not_touch_its_block():
    db = _DB(jobs={_JOB: _over_wide_frame()}, stored=["FORUMFEED_CLIENT_ID"])
    with _code(), patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)):
        resumed = await dp.recheck_secret_waits(db, "FORUMFEED_CLIENT_ID")
    assert resumed == [] and db.writes == []


async def test_check_again_on_an_over_wide_block_reads_only_the_steps_two():
    db = _DB(jobs={_JOB: _over_wide_frame()}, stored=["PAPERDESK_KEY_ID"])
    with _code(), patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)):
        out = await dp.resolve_decision(db, _JOB, "T10", choice=sq.CHECK_AGAIN)
    assert out["outcome"] == "not_yet" and out["missing"] == ["PAPERDESK_SECRET_KEY"]
