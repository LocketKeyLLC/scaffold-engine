"""§17.4280 — a hands-on step reaches the engine's own model server (Ollama) at an address the engine knows, instead of
asking the operator for it.

Live (job c937f020 T11, 2027-01-02): "Confirm Ollama qwen3:4b reachable" on laptop-runner asked for `<OLLAMA_HOST_URL>`
-- the engine's own Ollama (`http://172.18.0.1:11434`) on the host the runner is registered at
(`http://172.18.0.1:8790/mcp/`) -- so Run was off. The frame is the live one
(tests/fixtures/c937f020_t11_ollama_asked_2027_01_02.json; home folder masked).
"""
from __future__ import annotations

import inspect
import json
from pathlib import Path
from unittest.mock import patch

from app.modules import machine_values as mv
from app.modules import supervised_runs as sr

F = json.loads((Path(__file__).parent / "fixtures" / "c937f020_t11_ollama_asked_2027_01_02.json").read_text())
ENGINE_OLLAMA = "http://172.18.0.1:11434"
LAPTOP = "http://172.18.0.1:8790/mcp/"


def _for(endpoint: str, base: str = ENGINE_OLLAMA):
    with patch("app.config.settings.ollama_base_url", base):
        return mv.model_server_for(endpoint)


def test_where_the_runner_reaches_the_engines_ollama():
    assert _for(LAPTOP) == ENGINE_OLLAMA                                       # same host: the host owns the address
    assert _for("http://192.168.1.156:8790/mcp/") is None                     # a bridge address from another host
    assert _for("http://192.168.1.156:8790/mcp/", "http://192.168.1.40:11434/") == "http://192.168.1.40:11434"
    assert _for("http://192.168.1.156:8790/mcp/", "http://127.0.0.1:11434") is None
    assert _for("http://192.168.1.156:8790/mcp/", "http://ollama.lan:11434") is None   # a name: not vouched for
    assert _for("") is None and _for(LAPTOP, "") is None


def test_the_live_frame_is_filled_and_nothing_is_asked():
    assert [i["name"] for i in F["inputs"]] == ["OLLAMA_HOST_URL"]            # the live defect
    cmds, verify, files, notes = mv.read_the_model_server(F["commands"], F["verify"], F["files"], ENGINE_OLLAMA)
    assert not any("<OLLAMA_HOST_URL>" in c for c in cmds + verify)
    assert cmds[0] == f"curl -s --fail-with-body {ENGINE_OLLAMA}/api/tags" and notes
    assert sr.inputs_for(cmds, verify, "", files) == []
    assert mv.model_server_still_asked(F["inputs"], ENGINE_OLLAMA)[0]["why"].startswith(
        "<OLLAMA_HOST_URL> is not a question for the operator")
    assert mv.model_server_still_asked(F["inputs"], None) == []


def test_only_model_server_names_and_never_a_credential():
    for name in ("OLLAMA_HOST_URL", "OLLAMA_URL", "OLLAMA_HOST", "OLLAMA_BASE_URL", "LLM_BASE_URL", "MODEL_SERVER_URL"):
        assert mv.model_server_value(name, ENGINE_OLLAMA) == ENGINE_OLLAMA, name
    for name in ("OLLAMA_API_KEY", "OLLAMA_WEB_SEARCH_KEY", "MODEL_NAME", "PROWLARR_URL", "OLLAMA_TOKEN"):
        assert mv.model_server_value(name, ENGINE_OLLAMA) is None, name


def test_the_draft_is_told_and_frame_run_fills():
    block = mv.model_server_block(ENGINE_OLLAMA)
    assert ENGINE_OLLAMA in block and "Never ask the operator for it" in block and f"OLLAMA_HOST={ENGINE_OLLAMA}" in block
    assert mv.model_server_block(None) == ""
    assert "model_server_block(model_server_for(getattr(spec, \"endpoint\", None)))" in inspect.getsource(sr.draft_runbook)
    src = inspect.getsource(sr.frame_run)
    assert src.index("read_the_model_server(") < src.index("inputs = inputs_for(")      # filled before anything is asked
    assert "model_server_still_asked(inputs, _model_url)" in src
