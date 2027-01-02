"""§17.4290 — a POST to one of Ollama's read endpoints is a read, not a check that changes what it checks.

Live (job c937f020 T11 "Confirm Ollama qwen3:4b reachable", 2027-01-02 15:33): `curl … http://172.18.0.1:11434/api/show
-d '{"model":"qwen3:4b"}'` was refused by §17.1659, so Run was off. The frame is the live one
(tests/fixtures/c937f020_t11_ollama_read_2027_01_02.json; home folder masked).
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from app.modules.check_writes import a_check_that_writes

F = json.loads((Path(__file__).parent / "fixtures" / "c937f020_t11_ollama_read_2027_01_02.json").read_text())
NODE = {"title": F["title"]}


def test_the_live_block_is_no_longer_refused():
    assert F["refused"] and "/api/show" in F["refused"][0]["command"]           # the live defect
    with patch("app.config.settings.ollama_base_url", "http://172.18.0.1:11434"):
        assert a_check_that_writes(F["commands"], NODE) == []


def test_ollama_reads_pass_and_its_writes_and_other_services_do_not():
    reads = ["curl -s http://127.0.0.1:11434/api/generate -d '{\"model\":\"m\",\"prompt\":\"hi\"}'",
             "curl -s -X POST http://10.0.0.5:11434/api/chat -d '{}'",
             "curl -s http://10.0.0.5:11434/api/embed -d '{}'"]
    for c in reads:
        assert a_check_that_writes([c], NODE) == [], c
    writes = ["curl -s http://127.0.0.1:11434/api/pull -d '{\"model\":\"m\"}'",
              "curl -s -X DELETE http://127.0.0.1:11434/api/delete -d '{\"model\":\"m\"}'",
              "curl -s -X POST http://10.0.0.9:3000/api/chat -d '{\"msg\":\"x\"}'",          # not Ollama: a message sent
              "curl -s http://10.0.0.9:8080/api/generate -d '{}'"]
    for c in writes:
        assert a_check_that_writes([c], NODE), c


def test_the_engines_own_ollama_on_another_port_counts():
    c = "curl -s http://192.168.1.40:8001/api/show -d '{\"model\":\"m\"}'"
    with patch("app.config.settings.ollama_base_url", "http://192.168.1.40:8001"):
        assert a_check_that_writes([c], NODE) == []
    with patch("app.config.settings.ollama_base_url", "http://172.18.0.1:11434"):
        assert a_check_that_writes([c], NODE)
