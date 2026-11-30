"""§17.2083 — "are the keys stored?" is read from the engine's secret store, by name; it is never asked.

Live (job 5b4880c0, 2026-11-29): the paper-trading lab parked at `awaiting_decision` on "Are the end-to-end paper
trade keys stored in the engine's secrets?" with options that had the operator vouch for `ALPACA_API_KEY_ID` /
`ALPACA_API_SECRET_KEY` -- names the engine's own `runner_secrets` table answers. Stored -> met on the engine's
reading; missing -> a block naming exactly the missing names, which clears when they are stored.
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules import decision_pause as dp
from app.modules import secret_questions as sq

_KEYS_Q = {
    "node_key": "T10", "title": "Are the end-to-end paper trade keys stored in the engine's secrets?",
    "description": "", "depends_on": ["DELIVER"], "execution_order": 10, "tool_config": None,
    "prompt_template": ("The operator stores the keys only they hold on the engine's Machines page → Secrets, under the "
                        "UPPER_SNAKE names this job's code reads (`values_for(db, [...])` in its client step); the "
                        "engine never asks for a value in a step and never logs one. Answer when they are stored. "
                        "The names: `ALPACA_API_KEY_ID`, `ALPACA_API_SECRET_KEY`."),
}
_RUN_Q = {"node_key": "RUN", "title": "Has the end-to-end paper trade been made on the real account?",
          "description": "", "prompt_template": "Make the run through the lab's own entry points.", "depends_on": ["T10"],
          "execution_order": 11, "tool_config": None}
_CHOICE_Q = {"node_key": "T12", "title": "Which strategy should the lab trade first?", "description": "",
             "prompt_template": "Options: momentum, insider-follow.", "depends_on": [], "execution_order": 12,
             "tool_config": None}
_NAMES = ["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY"]
_JOB = "00000000-0000-0000-0000-0000000020a3"


# ── which steps ───────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.smoke
@pytest.mark.parametrize("title", [
    _KEYS_Q["title"],
    "Has the operator stored the Reddit credentials?",
    "Is ALPACA_API_KEY_ID set in the engine's secrets?",
    "Confirm the SEC contact token is saved",
])
def test_a_stored_question_is_recognised(title):
    assert sq.asks_if_stored({"title": title})


@pytest.mark.smoke
@pytest.mark.parametrize("node", [
    _RUN_Q, _CHOICE_Q,
    {"title": "Should the API key be stored in Vault or in the engine's secrets?"},   # a choice is the operator's
    {"title": "Decide P40 GPU passthrough strategy"},
    {"title": "Rotate the Sonarr API key monthly or quarterly?"},
    # §17.1764 — engine code's own fixed question keeps its own options
    {"title": "Are the keys stored?", "tool_config": {"decision": {"options": ["Approve", "Reject"]}}},
])
def test_what_is_not_a_stored_question(node):
    assert not sq.asks_if_stored(node)


@pytest.mark.smoke
def test_the_names_are_the_steps_own_minus_placeholders():
    node = {"title": "Are the keys stored?", "description": "Store `REDDIT_CLIENT_ID` and $REDDIT_CLIENT_SECRET; "
            "the key is used as <JELLYFIN_API_KEY> on the guest. UPPER_SNAKE names only. REDDIT_CLIENT_ID again."}
    assert sq.names_in_text(node) == ["REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET"]


# ── a fake database: answers by the SQL it is given, records the writes ────────────────────────────────

class _DB:
    def __init__(self, *, nodes=(), stored=(), jobs=None):
        self.nodes, self.stored, self.jobs = [dict(n) for n in nodes], set(stored), jobs or {}
        self.writes: list[tuple[str, dict]] = []
        self.secret_sql: list[str] = []
        self.commit, self.rollback = AsyncMock(), AsyncMock()

    async def execute(self, stmt, params=None):
        sql, p = str(stmt), dict(params or {})
        res = MagicMock()
        res.rowcount = 1
        if "runner_secrets" in sql:
            self.secret_sql.append(sql)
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
        return res


def _no_code():
    return patch.object(sq, "names_the_code_reads", AsyncMock(return_value=[]))


# ── the pause: hit, miss, non-match ───────────────────────────────────────────────────────────────────

async def test_names_all_stored_closes_the_step_on_the_engines_reading_and_asks_the_next():
    db = _DB(nodes=[_KEYS_Q, _CHOICE_Q], stored=_NAMES + ["SEC_USER_AGENT"])
    with _no_code():
        got = await dp.pending_decision(db, _JOB)
    assert got is not None and got["node_key"] == "T12" and "secrets" not in got     # the real question is still asked
    done = [(s, p) for s, p in db.writes if "SET status = 'done'" in s]
    assert len(done) == 1 and done[0][1]["nk"] == "T10"
    out = done[0][1]["out"]
    assert all(n in out for n in _NAMES) and "no value was read" in out
    rec = [json.loads(p["entry"]) for s, p in db.writes if "jsonb_build_object('decisions'" in s]
    assert rec == [{"T10": {"by": "engine_reading", "at": rec[0]["T10"]["at"], "secrets_stored": _NAMES,
                            "node_status": "done"}}]
    # presence by NAME: the store is read for names only, never a value
    assert db.secret_sql and all("value_enc" not in s and s.lstrip().startswith("SELECT name") for s in db.secret_sql)


async def test_one_name_missing_parks_a_block_that_names_only_that_one_and_asks_nothing():
    db = _DB(nodes=[_KEYS_Q, _CHOICE_Q], stored=["ALPACA_API_KEY_ID"])
    with _no_code():
        got = await dp.pending_decision(db, _JOB)
    assert got["node_key"] == "T10" and got["secrets"]["missing"] == ["ALPACA_API_SECRET_KEY"]
    assert not [w for w in db.writes if "SET status = 'done'" in w[0]]
    model = AsyncMock(side_effect=AssertionError("the block is not framed by the model"))
    with patch("app.model_router.tool_call", model):
        frame = await dp.frame_decision(got)
    model.assert_not_awaited()
    assert frame["kind"] == "secrets" and frame["missing"] == ["ALPACA_API_SECRET_KEY"] and frame["names"] == _NAMES
    assert "ALPACA_API_SECRET_KEY" in frame["question"] and "ALPACA_API_KEY_ID" not in frame["question"]
    assert "Machines page → Secrets" in frame["question"] and "already stored: ALPACA_API_KEY_ID" in frame["detail"]
    assert [o["label"] for o in frame["options"]] == [sq.CHECK_AGAIN]


async def test_a_step_naming_none_waits_on_the_code_read_names_of_the_service_it_names():
    # §17.2093 — the text names no secret but names its service: the job's code-read names narrowed to that service
    node = {**_KEYS_Q, "title": "Are the Alpaca paper trade keys stored in the engine's secrets?",
            "prompt_template": "Answer when they are stored."}
    db = _DB(nodes=[node], stored=["ALPACA_API_KEY_ID"])
    with patch.object(sq, "names_the_code_reads", AsyncMock(
            return_value=["ALPACA_API_KEY_ID", "ALPACA_API_SECRET_KEY", "SEC_USER_AGENT"])):
        got = await dp.pending_decision(db, _JOB)
    assert got["secrets"]["names"] == _NAMES and got["secrets"]["missing"] == ["ALPACA_API_SECRET_KEY"]


async def test_a_question_not_about_secrets_is_still_asked_and_the_store_is_not_read():
    db = _DB(nodes=[_CHOICE_Q, _RUN_Q], stored=_NAMES)
    with _no_code():
        got = await dp.pending_decision(db, _JOB)
    assert got["node_key"] == "T12" and "secrets" not in got
    assert db.secret_sql == [] and not db.writes


async def test_a_stored_question_with_no_name_to_read_is_still_asked():
    node = {**_KEYS_Q, "prompt_template": "Answer when they are stored."}
    db = _DB(nodes=[node])
    with _no_code():
        got = await dp.pending_decision(db, _JOB)
    assert got["node_key"] == "T10" and "secrets" not in got


# ── the answer: the store answers, whatever is typed ──────────────────────────────────────────────────

def _waiting(frame):
    return {_JOB: {"status": "awaiting_decision", "metadata": {"awaiting_decision": frame}}}


async def test_a_vouch_parked_before_the_fix_is_refused_while_a_name_is_missing():
    legacy = {"node_key": "T10", "title": _KEYS_Q["title"], "prompt_template": _KEYS_Q["prompt_template"],
              "options": [{"label": "Yes, stored"}], "framed": True}
    db = _DB(stored=["ALPACA_API_KEY_ID"], jobs=_waiting(legacy))
    with _no_code(), patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)) as tr:
        out = await dp.resolve_decision(db, _JOB, "T10", choice="Yes, stored")
        dele = await dp.resolve_decision(db, _JOB, "T10", choice=None, delegate=True)
    assert out["outcome"] == "not_yet" and out["missing"] == ["ALPACA_API_SECRET_KEY"]
    assert "ALPACA_API_SECRET_KEY" in out["evidence"] and "ALPACA_API_KEY_ID" not in out["evidence"]
    assert dele["outcome"] == "bad_choice"
    tr.assert_not_awaited()
    assert not [w for w in db.writes if "SET status = 'done'" in w[0]]


async def test_every_name_stored_resolves_on_the_reading_not_the_typed_word():
    block = sq.block_frame(_KEYS_Q, {"names": _NAMES, "missing": ["ALPACA_API_SECRET_KEY"], "stored": []})
    db = _DB(stored=_NAMES, jobs=_waiting({"node_key": "T10", "title": _KEYS_Q["title"], **block}))
    with _no_code(), patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)) as tr:
        out = await dp.resolve_decision(db, _JOB, "T10", choice="whatever")
    assert out["outcome"] == "resolved" and out["record"]["by"] == "engine_reading"
    done = [p for s, p in db.writes if "SET status = 'done'" in s]
    assert done and "Met on the engine's own reading" in done[0]["out"] and "whatever" not in done[0]["out"]
    assert tr.await_args.kwargs["to"] == "executing"


# ── storing a secret re-reads the blocks about it ─────────────────────────────────────────────────────

async def test_storing_the_last_name_clears_its_block_and_leaves_the_others():
    full = sq.block_frame(_KEYS_Q, {"names": _NAMES, "missing": ["ALPACA_API_SECRET_KEY"], "stored": ["ALPACA_API_KEY_ID"]})
    short = sq.block_frame(_KEYS_Q, {"names": ["ALPACA_API_SECRET_KEY", "REDDIT_CLIENT_ID"],
                                     "missing": ["ALPACA_API_SECRET_KEY", "REDDIT_CLIENT_ID"], "stored": []})
    j_full, j_short, j_other = _JOB, _JOB[:-1] + "b", _JOB[:-1] + "c"
    jobs = {
        j_full: {"status": "awaiting_decision", "metadata": {"awaiting_decision": {"node_key": "T10", **full}}},
        j_short: {"status": "awaiting_decision", "metadata": {"awaiting_decision": {"node_key": "T4", **short}}},
        j_other: {"status": "awaiting_decision", "metadata": {"awaiting_decision": {
            "node_key": "T12", "title": _CHOICE_Q["title"], "options": []}}},
    }
    db = _DB(stored=_NAMES, jobs=jobs)
    with _no_code(), patch("app.modules.decision_pause.transition", AsyncMock(return_value=True)):
        resumed = await dp.recheck_secret_waits(db, "ALPACA_API_SECRET_KEY")
    assert resumed == [j_full]
    redrawn = [p for s, p in db.writes if "jsonb_set(metadata, '{awaiting_decision}'" in s]
    assert len(redrawn) == 1 and redrawn[0]["jid"] == j_short
    patch_ = json.loads(redrawn[0]["patch"])
    assert patch_["missing"] == ["REDDIT_CLIENT_ID"] and "ALPACA_API_SECRET_KEY" not in patch_["question"]
    assert not [w for w in db.writes if w[1].get("jid") == j_other]


def test_the_secrets_save_route_rechecks_the_waits():
    import inspect

    from app.routers import machines
    src = inspect.getsource(machines.put_secret)
    assert "recheck_secret_waits(db, name)" in src and "restart_cleared(" in src
