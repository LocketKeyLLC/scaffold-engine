"""§17.2181 — chat-launched jobs run on the ENGINE's model roles.

The scaffold_router valves model_general/verifier/coder/router/fallback/
cloud_alt used to default to local tags (qwen2.5:7b, qwen3:4b, …). The live
valves.json carries no model_* keys, so those defaults applied, and
``_model_overrides()`` shipped them as per-job ``model_overrides`` — which beat
the engine's configured roles (``config.get_model``: override > settings). Every
/go /idea /confirm /execute job launched from chat ran on local 7B models while
GET /models/roles reported the engine's cloud picks.

Now: an unset valve sends NO override (the engine's /models/roles is the single
source of truth); only a role the operator explicitly pinned in this pipeline
is sent. ``/model set`` changes the ENGINE role (PUT /models/roles/{role}) and
clears a pinned valve so chat-launched jobs follow it; ``/model reset`` clears
engine overrides and leaves no valve pins behind.

Run: pytest --noconftest tests/test_chat_jobs_follow_engine_models_17_2181.py
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from tests._scaffold_router_setup import Pipeline

_OVERRIDE_ROLES = ("model_general", "model_verifier", "model_coder",
                   "model_router", "model_fallback", "model_cloud_alt")


@pytest.fixture
def pipe(tmp_path, monkeypatch):
    p = Pipeline()
    # Never touch the real valves.json from a test.
    monkeypatch.setattr(p, "_live_valves_path",
                        lambda: str(tmp_path / "valves.json"), raising=False)
    return p


def test_unset_valves_send_no_override(pipe):
    """A fresh pipeline (live valves.json has no model_* keys) sends {}."""
    for role in _OVERRIDE_ROLES:
        assert getattr(pipe.valves, role) == "", role
    assert pipe._model_overrides() == {}


def test_only_explicitly_pinned_roles_are_sent(pipe):
    pipe.valves.model_coder = "pinned-coder:1b"
    pipe.valves.model_router = "pinned-router:1b"
    assert pipe._model_overrides() == {"model_coder": "pinned-coder:1b",
                                       "model_router": "pinned-router:1b"}


def test_idea_payload_carries_no_local_default(pipe):
    """The /idea POST ships an empty override map, not qwen2.5:7b."""
    resp = MagicMock(status_code=200, text="{}")
    resp.json.return_value = {"job_id": "j1", "status": "awaiting_confirmation"}
    with patch("scaffold_router._HTTP_SESSION.post", return_value=resp) as post, \
         patch.object(pipe, "_fetch_work", return_value=None):
        out = pipe.pipe(user_message="/idea build a scraper", model_id="m",
                        messages=[{"role": "user", "content": "/idea build a scraper"}],
                        body={"stream": False})
        if hasattr(out, "__next__"):
            list(out)
    payloads = [c.kwargs.get("json") or {} for c in post.call_args_list]
    sent = [p["model_overrides"] for p in payloads if "model_overrides" in p]
    assert sent, payloads
    assert all(s == {} for s in sent), sent


@patch("scaffold_router._HTTP_SESSION.put")
@patch("scaffold_router._HTTP_SESSION.get")
def test_model_set_goes_to_engine_and_clears_a_pinned_valve(mock_get, mock_put, pipe, tmp_path):
    (tmp_path / "valves.json").write_text(json.dumps(
        {"model_general": "stale:7b", "api_key": "k"}))
    pipe.valves.model_general = "stale:7b"
    mock_get.return_value = MagicMock(status_code=200, raise_for_status=lambda: None,
                                      json=lambda: {"roles": [
                                          {"role": "model_general", "model": "old:cloud",
                                           "source": "env"}]})
    mock_put.return_value = MagicMock(status_code=200, json=lambda: {
        "role": "model_general", "model": "deepseek-v4.1-flash:cloud",
        "source": "override"})
    out = pipe._handle_model("/model set general deepseek-v4.1-flash:cloud")
    assert mock_put.call_args.args[0].endswith("/models/roles/model_general")
    assert "old:cloud" in out and "deepseek-v4.1-flash:cloud" in out
    # The pin is gone in memory AND on disk → chat jobs follow the engine.
    assert pipe.valves.model_general == ""
    assert "model_general" not in pipe._model_overrides()
    disk = json.loads((tmp_path / "valves.json").read_text())
    assert disk.get("model_general", "") == "" and disk["api_key"] == "k"
    assert "stale:7b" in out  # says exactly which pin it removed


@patch("scaffold_router._HTTP_SESSION.put")
@patch("scaffold_router._HTTP_SESSION.get")
def test_model_set_does_not_claim_a_valve_change_it_did_not_make(mock_get, mock_put, pipe):
    mock_get.return_value = MagicMock(status_code=200, raise_for_status=lambda: None,
                                      json=lambda: {"roles": []})
    mock_put.return_value = MagicMock(status_code=200, json=lambda: {
        "role": "model_verifier", "model": "glm:cloud", "source": "override"})
    out = pipe._handle_model("/model set verifier glm:cloud")
    assert "engine-wide" in out
    assert "valve" not in out.lower()
    assert pipe.valves.model_verifier == ""


@patch("scaffold_router._HTTP_SESSION.put")
@patch("scaffold_router._HTTP_SESSION.get")
def test_model_set_defers_validation_to_the_engine(mock_get, mock_put, pipe):
    """The engine validates (provider-aware, auto-pulls cloud tags); the
    pipeline no longer pre-rejects a tag that is not in its own Ollama list."""
    mock_get.return_value = MagicMock(status_code=200, raise_for_status=lambda: None,
                                      json=lambda: {"models": [{"name": "qwen2.5:7b"}]})
    mock_put.return_value = MagicMock(status_code=200, json=lambda: {
        "role": "model_general", "model": "gpt-5", "source": "override"})
    out = pipe._handle_model("/model set general gpt-5")
    assert mock_put.called
    assert "engine-wide" in out


@patch("scaffold_router._HTTP_SESSION.delete")
@patch("scaffold_router._HTTP_SESSION.get")
def test_model_reset_leaves_no_valve_pins(mock_get, mock_delete, pipe):
    mock_get.return_value = MagicMock(status_code=200, raise_for_status=lambda: None,
                                      json=lambda: {"roles": []})
    # §17.2924 — the reset is one DELETE /models/roles; nothing was overridden on the engine
    mock_delete.return_value = MagicMock(status_code=200, json=lambda: {"cleared": {}, "change_set_id": None})
    pipe.valves.model_general = "custom:13b"
    pipe.valves.model_router = "custom:1b"
    out = pipe._handle_model("/model reset")
    assert pipe._model_overrides() == {}
    assert "custom:13b" in out and "custom:1b" in out
