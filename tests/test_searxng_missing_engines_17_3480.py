"""§17.3480 — an engine SearXNG never LOADED is named, not counted as answering.

searxng 2026.12 marked startpage + mojeek `inactive` and made wikipedia/wikidata refuse to load without
`general.contact_url`. An explicit `engines=` list silently drops an engine SearXNG does not have — it never appears
in `unresponsive_engines` — so /health counted all four as answering while research had lost them. /health now reads
SearXNG's own `/config` (no upstream engine is asked) and reports the ones missing.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import health
from app.modules import research_extractors as rx


def _searx(loaded: list[str] | None, config_status: int = 200):
    """A SearXNG double: /healthz answers OK; /config lists `loaded` (None = /config is broken)."""
    def _resp(path: str, **_kw):
        r = MagicMock()
        if path == "/config":
            r.status_code = config_status
            if loaded is None:
                r.json = MagicMock(side_effect=ValueError("not json"))
            else:
                r.json = MagicMock(return_value={"engines": [{"name": n, "enabled": False} for n in loaded]})
        else:
            r.status_code, r.text = 200, "OK"
        return r

    client = MagicMock()
    client.get = AsyncMock(side_effect=_resp)
    return client


def _all_asked() -> list[str]:
    snap = rx.engine_health_snapshot("general")
    return list(dict.fromkeys(snap["backbone"] + rx.SEARXNG_FALLBACK_ENGINES.split(",")))


def test_the_snapshot_names_engines_searxng_did_not_load():
    loaded = set(_all_asked()) - {"startpage", "mojeek", "wikipedia"}
    snap = rx.engine_health_snapshot("general", loaded=loaded)
    assert snap["missing"] == ["startpage", "mojeek", "wikipedia"]
    assert "startpage" not in snap["answering"] and "mojeek" not in snap["answering"]
    assert "bing" in snap["answering"]


def test_an_unknown_loaded_set_assumes_nothing():
    snap = rx.engine_health_snapshot("general")
    assert snap["missing"] == [] and snap["answering"] == snap["backbone"]


def test_a_backbone_searxng_never_loaded_is_degraded():
    """Only the engines that are not even loaded left out of the floor: none of the backbone loaded → degraded."""
    snap = rx.engine_health_snapshot("general", loaded={"qwant"})
    assert snap["answering"] == [] and snap["degraded"] is True


@pytest.mark.asyncio
async def test_health_reports_the_missing_engines_and_warns():
    loaded = [e for e in _all_asked() if e not in ("startpage", "mojeek")]
    with patch("app.utils.http_clients.get_searxng_client", return_value=_searx(loaded)):
        out = await health._check_searxng()
    assert out["status"] == "up"
    assert out["missing_engines"] == ["startpage", "mojeek"]
    assert "startpage, mojeek" in out["missing_hint"] and "docker logs searxng" in out["missing_hint"]


@pytest.mark.asyncio
async def test_health_with_every_engine_loaded_says_nothing_extra():
    with patch("app.utils.http_clients.get_searxng_client", return_value=_searx(_all_asked())):
        out = await health._check_searxng()
    assert out["status"] == "up" and out["missing_engines"] == [] and "missing_hint" not in out


@pytest.mark.parametrize("loaded,status", [(None, 200), (["bing"], 500)])
@pytest.mark.asyncio
async def test_an_unreadable_config_is_not_a_missing_engine(loaded, status):
    with patch("app.utils.http_clients.get_searxng_client", return_value=_searx(loaded, status)):
        out = await health._check_searxng()
    assert out["status"] == "up" and out["missing_engines"] == []
