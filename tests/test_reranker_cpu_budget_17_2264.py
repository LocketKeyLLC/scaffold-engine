"""§17.2264–2266 — the CrossEncoder's CPU budget: pinned torch threads, a bounded
number of forward passes at once, and a token cap per pair. All three are applied
in the ONE loader / ONE scoring choke point the in-process path and the §17.1065
sidecar share."""
from __future__ import annotations

import logging
import sys
import threading
import time
import types

import pytest

import app.rerankers as rr
from app.config import settings


@pytest.fixture(autouse=True)
def _reset():
    saved = (rr._cross_encoder, rr._load_failed, rr._load_failed_at)
    rr._cross_encoder = None
    rr._load_failed = False
    rr._load_failed_at = 0.0
    yield
    rr._cross_encoder, rr._load_failed, rr._load_failed_at = saved


class _FakeTorch(types.ModuleType):
    def __init__(self, threads=4, interop=4, interop_refuses=False):
        super().__init__("torch")
        self.threads, self.interop, self.refuses = threads, interop, interop_refuses
        self.calls: list[tuple[str, int]] = []

    def set_num_threads(self, n):
        self.calls.append(("intra", n))
        self.threads = n

    def get_num_threads(self):
        return self.threads

    def set_num_interop_threads(self, n):
        self.calls.append(("inter", n))
        if self.refuses:
            raise RuntimeError("cannot set number of interop threads after parallel work has started")
        self.interop = n

    def get_num_interop_threads(self):
        return self.interop


def _install(monkeypatch, torch_mod):
    seen: list[dict] = []

    class _CE:
        def __init__(self, name, **kw):
            seen.append(kw)
            self.max_seq_length = kw.get("max_length", 512)

    st = types.ModuleType("sentence_transformers")
    st.CrossEncoder = _CE
    monkeypatch.setitem(sys.modules, "sentence_transformers", st)
    monkeypatch.setitem(sys.modules, "torch", torch_mod)
    return seen


def _loaded_line(caplog) -> str:
    return next(r.getMessage() for r in caplog.records if r.getMessage().startswith("crossencoder_loaded"))


@pytest.mark.smoke
def test_loader_pins_threads_and_caps_pair_length_and_logs_them(monkeypatch, caplog):
    t = _FakeTorch()
    seen = _install(monkeypatch, t)
    monkeypatch.setattr(settings, "reranker_torch_threads", 2)
    monkeypatch.setattr(settings, "reranker_max_length", 256)
    monkeypatch.setattr(settings, "reranker_max_concurrency", 1)
    with caplog.at_level(logging.INFO, logger="app.rerankers"):
        assert rr._get_cross_encoder() is not None
    assert ("intra", 2) in t.calls and ("inter", 1) in t.calls
    assert seen == [{"trust_remote_code": True, "max_length": 256}]
    line = _loaded_line(caplog)
    assert "torch_threads=2" in line and "interop_threads=1" in line
    assert "max_length=256" in line and "max_concurrency=1" in line


@pytest.mark.smoke
def test_zero_leaves_torch_and_model_defaults(monkeypatch, caplog):
    t = _FakeTorch(threads=4, interop=4)
    seen = _install(monkeypatch, t)
    monkeypatch.setattr(settings, "reranker_torch_threads", 0)
    monkeypatch.setattr(settings, "reranker_max_length", 0)
    with caplog.at_level(logging.INFO, logger="app.rerankers"):
        assert rr._get_cross_encoder() is not None
    assert t.calls == []
    assert seen == [{"trust_remote_code": True}]
    line = _loaded_line(caplog)
    assert "torch_threads=4" in line and "interop_threads=4" in line  # the EFFECTIVE counts


@pytest.mark.smoke
def test_interop_refusal_keeps_the_pool_and_still_loads(monkeypatch):
    t = _FakeTorch(threads=4, interop=4, interop_refuses=True)
    _install(monkeypatch, t)
    monkeypatch.setattr(settings, "reranker_torch_threads", 2)
    assert rr._get_cross_encoder() is not None
    assert t.threads == 2 and t.interop == 4
    assert rr.reranker_load_failed() is False


def _peak_concurrency(monkeypatch, bound: int, callers: int = 4) -> int:
    """Run ``callers`` rerank calls at once through the real in-process path
    with a model whose forward pass takes 50 ms; return the most passes that
    were inside the model at the same time."""
    monkeypatch.setattr(settings, "reranker_max_concurrency", bound)
    live = {"now": 0, "peak": 0}
    lock = threading.Lock()

    class _M:
        def predict(self, pairs, activation_fn=None):
            with lock:
                live["now"] += 1
                live["peak"] = max(live["peak"], live["now"])
            time.sleep(0.05)
            with lock:
                live["now"] -= 1
            return [0.0 for _ in pairs]

    monkeypatch.setattr(rr, "_get_cross_encoder", lambda: _M())
    out: list = []
    ths = [threading.Thread(target=lambda i=i: out.append(
        rr.rerank_cross_encoder(f"q{i}", ["a", "b", "c"], top_k=3))) for i in range(callers)]
    for th in ths:
        th.start()
    for th in ths:
        th.join()
    assert len(out) == callers and all(r is not None and len(r.items) == 3 for r in out)
    return live["peak"]


@pytest.mark.smoke
def test_bounded_concurrency_serialises_forward_passes(monkeypatch):
    assert _peak_concurrency(monkeypatch, 1) == 1
    assert _peak_concurrency(monkeypatch, 2) == 2


@pytest.mark.smoke
def test_zero_concurrency_bound_is_unbounded(monkeypatch):
    # the control: without the bound, the same four callers overlap
    assert _peak_concurrency(monkeypatch, 0) > 1


@pytest.mark.smoke
def test_queue_time_is_not_counted_as_model_latency(monkeypatch):
    monkeypatch.setattr(settings, "reranker_max_concurrency", 1)
    sem = rr._rerank_slot()
    assert sem is not None
    sem.acquire()
    threading.Timer(0.2, sem.release).start()
    scores, queued_ms, _ = rr.predict_bounded(None, [["q", "d"]], scorer=lambda: [1.0])
    assert scores == [1.0] and queued_ms >= 150


def test_sidecar_scores_through_the_same_choke_point(monkeypatch):
    import asyncio

    import app.reranker_service as svc

    calls = []

    def _spy(model, pairs, scorer=None):
        calls.append(len(pairs))
        return [0.5 for _ in pairs], 0.0, time.monotonic()

    monkeypatch.setattr(svc, "_get_cross_encoder", lambda: object())
    monkeypatch.setattr(svc, "predict_bounded", _spy)
    out = asyncio.run(svc.rerank(svc.RerankRequest(query="q", texts=["a", "b"])))
    assert calls == [2] and [r["index"] for r in out] == [0, 1]
