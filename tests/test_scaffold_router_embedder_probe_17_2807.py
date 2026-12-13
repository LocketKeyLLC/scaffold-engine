"""§17.2807 — scaffold_router loads when Ollama is down.

`Pipeline.__init__` raised RuntimeError("Embedder probe failed") whenever the
embedder probe failed (Ollama not listening yet after a host reboot, or
restarting), and the pipelines loader then quarantined the primary chat
pipeline. The probe now runs in `on_startup`, warn-only with a short timeout;
`/model probe` stays the strict check.
"""
import asyncio
from unittest.mock import patch

import pytest
import requests

from tests._scaffold_router_setup import Pipeline, _mod


def _down(self, model=None, timeout=None):
    raise AssertionError("the probe must not run in __init__")


def test_init_never_probes_and_never_raises():
    with patch.object(Pipeline, "_probe_embedder_dim", _down):
        p = Pipeline()            # used to raise RuntimeError when the probe failed
    assert p._embedder_probe is None


@pytest.mark.parametrize("probe", [
    lambda self, model=None, timeout=None: (False, "cannot reach Ollama at http://ollama.invalid:11434"),
    lambda self, model=None, timeout=None: (_ for _ in ()).throw(requests.exceptions.ConnectionError("down")),
])
def test_on_startup_is_warn_only(probe, caplog):
    p = Pipeline()
    with patch.object(Pipeline, "_probe_embedder_dim", probe):
        asyncio.run(p.on_startup())   # must not raise
    assert p._embedder_probe[0] is False
    assert "Embedder probe failed" in caplog.text


def test_on_startup_uses_a_short_timeout_and_records_ok():
    seen = {}

    def probe(self, model=None, timeout=None):
        seen["timeout"] = timeout
        return True, "qwen3-embedding native dim=4096"

    p = Pipeline()
    with patch.object(Pipeline, "_probe_embedder_dim", probe):
        asyncio.run(p.on_startup())
    assert seen["timeout"] is not None and seen["timeout"] <= 5
    assert p._embedder_probe == (True, "qwen3-embedding native dim=4096")


def test_model_probe_stays_strict_and_shows_the_startup_result():
    p = Pipeline()
    p._embedder_probe = (False, "cannot reach Ollama")
    with patch.object(Pipeline, "_probe_embedder_dim",
                      lambda self, model=None, timeout=None: (False, "dim=256 < 512")):
        out = p._model_probe()
    assert "Embedder probe: FAIL" in out and "dim=256" in out
    assert "At pipelines start: FAIL" in out


def test_real_probe_honours_the_timeout_argument():
    """The un-stubbed probe passes the short timeout to the HTTP call."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("sr_fresh_17_2807", _mod.__file__)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    real = fresh.Pipeline._probe_embedder_dim
    p = Pipeline()
    with patch.object(_mod._HTTP_SESSION, "post",
                      side_effect=requests.exceptions.ConnectionError("refused")) as post, \
         patch.object(fresh, "_HTTP_SESSION", _mod._HTTP_SESSION):
        ok, msg = real(p, timeout=5)
    assert ok is False and "cannot reach Ollama" in msg
    assert post.call_args.kwargs["timeout"] == 5
