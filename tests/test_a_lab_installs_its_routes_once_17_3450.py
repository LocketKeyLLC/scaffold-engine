"""§17.3450 — the paper lab's install(app) runs on every lifespan start; its routes go on the app once, so a
restarted lifespan never duplicates them (seven "Duplicate Operation ID" warnings per test run)."""
from fastapi import FastAPI

from app.modules import paper_wire_engine_entry_module as lab


def test_installing_twice_adds_the_routes_once(monkeypatch, tmp_path):
    monkeypatch.setattr(lab, "get_scheduler", lambda: None)
    monkeypatch.setattr(lab, "_start_stream_consumer", lambda: None)
    monkeypatch.setattr(lab, "install_static_assets", lambda app: None)
    def _ops(app):
        app.openapi_schema = None
        return [op["operationId"] for path, item in app.openapi()["paths"].items() if path.startswith(lab.ROUTER_PREFIX)
                for op in item.values()]

    app = FastAPI()
    lab.install(app)
    first = _ops(app)
    lab.install(app)
    assert len(first) >= 7 and _ops(app) == first
    assert len(app.router.routes) == len(FastAPI().router.routes) + 1   # one included router, not two
