"""§17.2912 — the OWUI pipeline sends an Idempotency-Key on POST /ideate (/idea and the /go auto-chain) and on
POST /assist/{sid}/submit (submit and skip): one fresh key per user action, reused on its one retry after a dropped
connection or an in-flight 409 + Retry-After, so the retry cannot create a second job or commit a step twice."""
from unittest.mock import patch

import pytest
import requests

from tests._scaffold_router_setup import Pipeline, _make_response, _mod as _router_mod

_vendor = _router_mod._assist
_SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def pipe():
    p = Pipeline()
    p.valves.api_key = "test-key-2912"
    return p


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(_router_mod.time, "sleep", lambda s: None)


def _keys(mock_post):
    return [c.kwargs["headers"].get("Idempotency-Key") for c in mock_post.call_args_list]


def _in_flight():
    r = _make_response(409, {"detail": "still being processed"})
    r.headers = {"Retry-After": "2"}
    return r


@patch("scaffold_router._HTTP_SESSION.post")
def test_idea_retries_a_dropped_connection_with_the_same_key(mock_post, pipe):
    mock_post.side_effect = [requests.exceptions.ConnectionError("reset"),
                             _make_response(200, {"job_id": "new-job-2912", "status": "awaiting_confirmation"})]
    out = pipe._handle_command("/idea Build a homelab monitoring dashboard")
    assert "new-job-2912" in out
    keys = _keys(mock_post)
    assert len(keys) == 2 and keys[0] and keys[0] == keys[1]
    assert all(c.kwargs["headers"].get("X-API-Key") == "test-key-2912" for c in mock_post.call_args_list)


@patch("scaffold_router._HTTP_SESSION.post")
def test_submit_and_skip_each_get_their_own_key_and_an_in_flight_409_is_retried(mock_post, pipe):
    mock_post.side_effect = [_in_flight(), _make_response(200, {"status": "committed", "committed": True}),
                             _make_response(200, {"status": "skipped"})]
    with patch.object(_vendor, "assist_next", lambda *a, **k: iter(())):
        "".join(_vendor.assist_submit(pipe, _SID, "T2", "done with this step"))
        "".join(_vendor.assist_skip(pipe, _SID, "T3"))
    urls = [c.args[0] for c in mock_post.call_args_list]
    assert all(u.endswith(f"/assist/{_SID}/submit") for u in urls) and len(urls) == 3
    keys = _keys(mock_post)
    assert keys[0] == keys[1] and keys[2] and keys[2] != keys[0]


@patch("scaffold_router._HTTP_SESSION.post")
def test_go_auto_chain_sends_a_key_on_ideate(mock_post, pipe):
    pipe.valves.decompose_on_go = False
    pipe.valves.keepalive_interval = 0
    mock_post.return_value = _make_response(200, {"job_id": "j-2912", "status": "awaiting_confirmation",
                                                  "feasibility": {"feasible": True}})
    "".join(pipe._auto_chain("Build a CLI that converts screenshots to PDF"))
    first = mock_post.call_args_list[0]
    assert first.args[0].endswith("/ideate")
    assert first.kwargs["headers"].get("Idempotency-Key")


@patch("scaffold_router._HTTP_SESSION.post")
def test_the_retry_is_bounded_and_a_plain_conflict_is_not_retried(mock_post, pipe):
    mock_post.side_effect = [_in_flight(), _in_flight(), _in_flight()]
    r = _router_mod._post_idempotent("http://engine/ideate", json={"idea": "x"}, headers={}, timeout=5)
    assert r.status_code == 409 and mock_post.call_count == 2

    mock_post.reset_mock()
    mock_post.side_effect = [_make_response(409, {"detail": "state conflict"}), _make_response(200, {})]
    r = _router_mod._post_idempotent("http://engine/ideate", json={"idea": "x"}, headers={}, timeout=5)
    assert r.status_code == 409 and mock_post.call_count == 1      # MagicMock headers: not a Retry-After string

    mock_post.reset_mock()
    mock_post.side_effect = [requests.exceptions.ConnectionError("a"), requests.exceptions.ConnectionError("b")]
    with pytest.raises(requests.exceptions.ConnectionError):
        _router_mod._post_idempotent("http://engine/ideate", json={}, headers={}, timeout=5)
    assert mock_post.call_count == 2
