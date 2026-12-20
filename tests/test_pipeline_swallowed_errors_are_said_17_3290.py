"""§17.3290 — the OWUI pipeline's silent excepts (ruff S110/S112) on the paths an operator depends on.

- record_turn_bg: a raw-turn capture that failed (transport error OR a non-200 answer, which was never read) left
  no trace — a turn missing from the transcript looked like a turn never sent.
- the server-turn renderer: a frame whose data was not JSON was skipped with `except Exception: continue`.
Run with --noconftest (pipeline tests).
"""
from __future__ import annotations

import json
import logging
from unittest.mock import patch

import pytest

from tests._scaffold_router_setup import Pipeline, _mod as _router_mod

_vendor = _router_mod._assist
_SID = "11111111-2222-3333-4444-555555555555"


class _SyncThread:
    def __init__(self, target):
        self.target = target

    def start(self):
        self.target()


class _Resp:
    def __init__(self, status):
        self.status_code = status


class _Session:
    def __init__(self, outcome):
        self.outcome = outcome
        self.posts = 0

    def post(self, *a, **k):
        self.posts += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return _Resp(self.outcome)


@pytest.fixture
def pipe():
    p = Pipeline()
    p.valves.keepalive_interval = 0.05
    return p


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]


@pytest.mark.parametrize("outcome,needle", [
    (ConnectionError("orchestrator refused"), "orchestrator refused"),
    (503, "http=503"),
])
def test_turn_capture_failure_is_said(pipe, caplog, outcome, needle):
    caplog.set_level(logging.DEBUG)
    sess = _Session(outcome)
    with patch.object(_vendor, "_thread", side_effect=lambda p, target: _SyncThread(target)), \
         patch.object(_vendor, "_ss", return_value=sess):
        _vendor.record_turn_bg(pipe, _SID, "my disk is full", kind="message")
    assert sess.posts == 1
    lost = [m for m in _warnings(caplog) if "assist_turn_capture_lost" in m]
    assert len(lost) == 1 and needle in lost[0]


def test_turn_capture_success_is_quiet(pipe, caplog):
    caplog.set_level(logging.DEBUG)
    with patch.object(_vendor, "_thread", side_effect=lambda p, target: _SyncThread(target)), \
         patch.object(_vendor, "_ss", return_value=_Session(200)):
        _vendor.record_turn_bg(pipe, _SID, "my disk is full", kind="message")
    assert not [m for m in _warnings(caplog) if "assist_turn_capture_lost" in m]


def test_server_turn_says_an_unparsable_frame_and_keeps_rendering(pipe, caplog):
    caplog.set_level(logging.DEBUG)
    pipe.valves.assist_server_turn_loop = True
    S = type(pipe).pipe.__globals__["_SSE"]

    def reader(url, body, q, *, stop_event=None, r_holder=None):
        q.put(("event", S.ASSIST_TURN_STATUS, "{not json"))                     # a frame the renderer cannot read
        q.put(("event", S.ASSIST_ANSWER, json.dumps({"kind": "note", "text": "the answer after it"})))
        q.put(("event", S.ASSIST_TURN_DONE, json.dumps({"handled": "note"})))
        q.put(("done", None, None))

    with patch.object(pipe, "_stream_sse_to_queue", side_effect=reader):
        out = "".join(_vendor.assist_server_turn(pipe, _SID, "hello"))
    assert "the answer after it" in out
    bad = [m for m in _warnings(caplog) if "assist_sse_frame_unparsed" in m]
    assert len(bad) == 1 and "{not json" in bad[0]
