"""§17.3420 — the reranker sidecar warms its model in a lifespan, not FastAPI's deprecated ``on_event``, and no
engine module goes back to ``on_event``."""
import re
from pathlib import Path

from fastapi.testclient import TestClient


def test_the_sidecar_loads_its_model_at_startup(monkeypatch):
    import app.reranker_service as svc

    loads = []
    monkeypatch.setattr(svc, "_get_cross_encoder", lambda: loads.append(1))
    assert loads == []
    with TestClient(svc.app) as client:
        assert loads == [1]
        assert client.get("/health").status_code == 200


def test_no_engine_module_uses_the_deprecated_on_event():
    hits = [f"{p}:{n}" for root in ("app", "docker", "pipelines", "cli", "sdk") for p in Path(root).rglob("*.py")
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
            if re.search(r"\.on_event\(", line)]
    assert not hits, hits
