"""§17.740 — `/assist <sub>` slash commands resolve the session via the
chat_id-independent /work fallback when there's no explicit id and no chatmap.

This host's OWUI sends NO chat_id, so the chatmap recall always returns None.
Before §17.740, `/assist next` (and submit/skip/…) then demanded an explicit
session id — even though exactly one session was active and the NL path + the
top-level `/next` already resumed it via `_sole_active_session_via_work`.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from tests._scaffold_router_setup import Pipeline, _mod

_ah = _mod._assist


@pytest.fixture
def pipe():
    return Pipeline()


_SID = "c308ae02-5ea1-4e35-9df0-476d62d5e341"
_WORK = {"session_id": _SID, "last_node_key": "ADD1", "status": "active"}


def test_resolve_session_id_prefers_explicit_uuid(pipe):
    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=_WORK):
        sid, rest = _ah.resolve_session_id(pipe, [_SID, "x"], None)
    assert sid == _SID and rest == ["x"]


def test_resolve_session_id_uses_chatmap_when_present(pipe):
    with patch.object(_ah, "assist_recall", return_value={"session_id": "from-map"}), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=_WORK) as work:
        sid, _ = _ah.resolve_session_id(pipe, [], "chat-1")
    assert sid == "from-map"
    work.assert_not_called()   # chatmap wins over the work fallback


def test_resolve_session_id_falls_back_to_work_when_no_chatid(pipe):
    # §17.740 — the reported case: no chat_id, empty chatmap → resolve the sole
    # active session from /work instead of demanding an explicit id.
    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=_WORK):
        sid, _ = _ah.resolve_session_id(pipe, [], None)
    assert sid == _SID


def test_resolve_session_id_none_when_no_active_session(pipe):
    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=None):
        sid, _ = _ah.resolve_session_id(pipe, [], None)
    assert sid is None


def test_resolve_session_id_failsoft_on_work_error(pipe):
    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", side_effect=RuntimeError("boom")):
        sid, _ = _ah.resolve_session_id(pipe, [], None)
    assert sid is None   # never raises


def test_slash_recall_node_key_falls_back_to_work_current_step(pipe):
    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=_WORK):
        nk = _ah._slash_recall_node_key(pipe, None, None)
    assert nk == "ADD1"


def test_plain_recall_node_key_does_NOT_use_work_fallback(pipe):
    # §17.740 — the NL-path helper is unchanged (no work fallback), so its
    # "no node -> advance" behavior is preserved.
    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=_WORK) as work:
        nk = _ah._recall_node_key(pipe, None, None)
    assert nk is None
    work.assert_not_called()


def test_assist_next_slash_resumes_via_work_fallback(pipe):
    # End-to-end: `/assist next` with no id + no chat_id → dispatch resolves the
    # sole active session and presents it (no "requires session id" message).
    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=_WORK), \
         patch.object(_ah, "assist_next",
                      return_value=iter(["PRESENTED-NEXT"])) as nxt:
        out = "".join(_ah.dispatch_assist_sub(pipe, "next", [], "", chat_id=None))
    assert "PRESENTED-NEXT" in out
    assert "No active assist session" not in out
    assert nxt.call_args.args[1] == _SID   # resolved session id passed through


# §17.2806 — a remembered step key is used only for the session it belongs to.
_SID_OLD = "aaaaaaaa-1111-4222-8333-444444444444"


class _Resp:
    def __init__(self, code, body):
        self.status_code, self._body = code, body

    def json(self):
        return self._body


def test_explicit_older_session_never_takes_the_newer_sessions_step(pipe):
    """Two active sessions: /work answers the newer one (_SID, at ADD1). `/assist
    skip <older sid>` with no key must use the OLDER session's own current step."""
    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=_WORK), \
         patch.object(_mod._HTTP_SESSION, "get",
                      return_value=_Resp(200, {"session_id": _SID_OLD, "current_node_key": "T4"})) as get:
        nk = _ah._slash_recall_node_key(pipe, None, None, _SID_OLD)
    assert nk == "T4"
    assert get.call_args[0][0].endswith(f"/assist/{_SID_OLD}")


def test_chatmap_step_for_another_session_is_not_used(pipe):
    with patch.object(_ah, "assist_recall", return_value={"session_id": _SID, "last_node_key": "ADD1"}), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=None), \
         patch.object(_mod._HTTP_SESSION, "get",
                      return_value=_Resp(200, {"session_id": _SID_OLD, "current_node_key": "T9"})):
        assert _ah._slash_recall_node_key(pipe, "chat-1", None, _SID_OLD) == "T9"


def test_remembered_step_for_the_same_session_is_used_without_a_read(pipe):
    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=_WORK), \
         patch.object(_mod._HTTP_SESSION, "get") as get:
        assert _ah._slash_recall_node_key(pipe, None, None, _SID) == "ADD1"
    get.assert_not_called()


def test_unreadable_session_yields_no_guess(pipe):
    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=_WORK), \
         patch.object(_mod._HTTP_SESSION, "get", return_value=_Resp(404, {"detail": "nope"})):
        assert _ah._slash_recall_node_key(pipe, None, None, _SID_OLD) is None


def test_dispatch_skip_with_explicit_old_session_posts_its_own_step(pipe):
    posted = {}

    def _skip(p, sid, node_key, chat_id=None):
        posted["sid"], posted["nk"] = sid, node_key
        yield "ok"

    with patch.object(_ah, "assist_recall", return_value=None), \
         patch.object(pipe, "_sole_active_session_via_work", return_value=_WORK), \
         patch.object(_mod._HTTP_SESSION, "get",
                      return_value=_Resp(200, {"session_id": _SID_OLD, "current_node_key": "T4"})), \
         patch.object(_ah, "assist_skip", _skip):
        list(_ah.dispatch_assist_sub(pipe, "skip", [_SID_OLD], "", chat_id=None))
    assert posted == {"sid": _SID_OLD, "nk": "T4"}
