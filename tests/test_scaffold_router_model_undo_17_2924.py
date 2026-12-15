"""§17.2924 — OWUI ``/model undo`` / ``/model changes`` and the NL "undo that model change".

The card is the engine's own dry run (``POST /models/undo {"dry_run": true}``): each role's value now → the value it
gets back. Nothing changes until *go*; *go* undoes THAT change-set by id. A refusal (409: a role changed after it) is
shown with the engine's reason and no card. The response bodies below are the shapes the orchestrator's
``undo_model_change`` / ``get_model_changes`` routes return (tests/integration/test_model_undo_17_2921_db.py drives
those routes on Postgres).

Run with --noconftest (pipeline test).
"""
from unittest.mock import patch

import pytest

from tests._scaffold_router_setup import Pipeline, _make_response, _mod

CS = "4f1d2c3b-aaaa-4bbb-8ccc-0123456789ab"
UNDONE = {
    "id": CS, "created_at": "2026-12-14T10:00:00+00:00", "actor": "operator-1", "scope": "roles-reset",
    "undo_of": None, "undoable": True,
    "changes": {"model_coder": {"before": {"model": "kimi-k2:cloud", "provider": "ollama"}, "after": None},
                "model_general": {"before": {"model": "claude-opus-test", "provider": "anthropic"}, "after": None}},
}
PREVIEW = {"undone": UNDONE, "restore": {r: c["before"] for r, c in UNDONE["changes"].items()},
           "change_set": None, "dry_run": True}
DONE = {**PREVIEW, "dry_run": False, "change_set": {**UNDONE, "id": "9e9e9e9e-aaaa-4bbb-8ccc-0123456789ab",
                                                    "scope": "undo", "undo_of": CS}}


@pytest.fixture
def pipe():
    return Pipeline()


def _card(pipe, msg="/model undo"):
    with patch.object(_mod._HTTP_SESSION, "post", return_value=_make_response(200, PREVIEW)) as post:
        card = pipe._handle_model(msg)
    return card, post


def test_the_card_shows_each_role_now_and_what_comes_back_and_changes_nothing(pipe):
    card, post = _card(pipe)
    assert post.call_count == 1
    assert post.call_args.args[0].endswith("/models/undo")
    assert post.call_args.kwargs["json"] == {"dry_run": True}             # a preview only
    assert "`coder`: `(env default)` → `kimi-k2:cloud [ollama]`" in card
    assert "`general`: `(env default)` → `claude-opus-test [anthropic]`" in card
    assert "EVERY job" in card and "roles-reset" in card and "NL_CONFIRM:" in card


def test_go_undoes_the_change_set_the_card_showed(pipe):
    card, _ = _card(pipe)
    pend = pipe._extract_pending_nl_confirm([{"role": "assistant", "content": card}])
    assert pend["intent"] == "model_undo" and pend["slots"] == {"change_set_id": CS}
    with patch.object(_mod._HTTP_SESSION, "post", return_value=_make_response(200, DONE)) as post:
        out = "".join(pipe._execute_nl_action(pend))
    assert post.call_args.kwargs["json"] == {"change_set_id": CS}
    assert "Restored" in out and "`coder`: `kimi-k2:cloud [ollama]`" in out
    assert "again re-applies" in out


def test_a_card_for_a_named_change_set_previews_that_one(pipe):
    _, post = _card(pipe, f"/model undo {CS}")
    assert post.call_args.kwargs["json"] == {"dry_run": True, "change_set_id": CS}


def test_a_bad_id_is_refused_before_any_request(pipe):
    with patch.object(_mod._HTTP_SESSION, "post") as post:
        out = pipe._handle_model("/model undo 1;drop")
    assert "Usage" in out
    post.assert_not_called()


def test_a_forged_card_slot_is_refused(pipe):
    with patch.object(_mod._HTTP_SESSION, "post") as post:
        out = "".join(pipe._execute_nl_action({"intent": "model_undo", "slots": {"change_set_id": "x --all"}}))
    assert "did not name a valid model change" in out
    post.assert_not_called()


def test_a_drift_refusal_names_each_role_and_renders_no_card(pipe):
    detail = {"detail": {"message": "the model roles changed after that change-set; undo refused for: model_general",
                         "drifted": {"model_general": {"expected": None,
                                                       "current": {"model": "bob:7b", "provider": "ollama"}}},
                         "change_set": UNDONE}}
    with patch.object(_mod._HTTP_SESSION, "post", return_value=_make_response(409, detail)):
        out = pipe._handle_model("/model undo")
    assert "Undo refused" in out and "NL_CONFIRM" not in out
    assert "`general`: now `bob:7b [ollama]`" in out and "(env default)" in out
    assert "coder" not in out                                            # only the drifted role is named


def test_nothing_to_undo_and_a_profile_change_say_why(pipe):
    with patch.object(_mod._HTTP_SESSION, "post", return_value=_make_response(404, {"detail": {
            "message": "no model change of yours to undo", "drifted": {}, "change_set": None}})):
        out = pipe._handle_model("/model undo")
    assert out.startswith("Nothing to undo") and "NL_CONFIRM" not in out
    with patch.object(_mod._HTTP_SESSION, "post", return_value=_make_response(409, {"detail": {
            "message": "change-set x (profile) cannot be undone — turn the profile off with `/model profile off`",
            "drifted": {}, "change_set": None}})):
        out = pipe._handle_model("/model undo")
    assert "/model profile off" in out and "NL_CONFIRM" not in out
    with patch.object(_mod._HTTP_SESSION, "post", return_value=_make_response(404, {"detail": "Not Found"})):
        out = pipe._handle_model("/model undo")
    assert "Engine lacks `/models/undo`" in out


@pytest.mark.parametrize("phrase", ["undo that model change", "Undo the last model change.", "revert the model reset"])
def test_the_nl_phrase_routes_to_the_same_card(pipe, phrase):
    assert _mod._fast_classify_command(phrase) == "model_undo"
    with patch.object(_mod._HTTP_SESSION, "post", return_value=_make_response(200, PREVIEW)) as post:
        card = "".join(pipe._dispatch_nl_command("model_undo", {}, phrase))
    assert "NL_CONFIRM:" in card and post.call_args.kwargs["json"] == {"dry_run": True}
    pend = pipe._extract_pending_nl_confirm([{"role": "assistant", "content": card}])
    assert "left as they are" in pipe._render_confirm_cancelled(pend)


def test_changes_lists_each_role_before_and_after(pipe):
    rows = {"changes": [
        {**UNDONE},
        {"id": "p1", "created_at": "t0", "actor": "operator-1", "scope": "profile", "undo_of": None,
         "undoable": False, "changes": {"model_verifier": {"before": None,
                                                           "after": {"model": "k:cloud", "provider": "ollama"}}}},
    ]}
    with patch.object(_mod._HTTP_SESSION, "get", return_value=_make_response(200, rows)) as get:
        out = pipe._handle_model("/model changes 5")
    assert get.call_args.kwargs["params"] == {"limit": 5}
    assert "`coder`: `kimi-k2:cloud [ollama]` → `(env default)`" in out
    assert "`verifier`: `(env default)` → `k:cloud [ollama]`" in out
    lines = out.splitlines()
    assert "not undoable" in next(ln for ln in lines if "`p1`" in ln)
    assert "not undoable" not in next(ln for ln in lines if CS in ln)
