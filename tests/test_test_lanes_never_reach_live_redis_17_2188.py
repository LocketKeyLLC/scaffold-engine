"""§17.2188 / §17.2189 — a test lane and `make fuzz-api` never write to the live engine's stores.

2026-12-05: the live Redis held ``runframes:job-1``…``job-13`` and ``runframes:disconnect-test-job`` — the
run-broker tests mirror frames to ``settings.redis_url``, whose default is the live ``scaffold-redis``, and the
unit lanes run on ``ai-network``. The same night ``make fuzz-api`` (a "throwaway" orchestrator) ran POST fuzzing
against the live database, Milvus and Redis with the operator's admin key: it overwrote the operator login and
a runner's endpoint and token, and ingested 10,778 junk rows into ``toon_v2``.
"""
import os
import re
from pathlib import Path

import pytest

from tests import _live_write_guard as g

REPO = Path(__file__).resolve().parents[1]
_never = lambda h, p: False   # noqa: E731 — nothing answers on loopback
_always = lambda h, p: True   # noqa: E731


@pytest.mark.parametrize("url,probe,live", [
    ("redis://scaffold-redis:6379/0", _never, True),
    ("redis://scaffold-redis:6380/2", _never, True),        # the service name is the engine's, any port/db
    ("scaffold-redis", _never, True),
    ("redis://127.0.0.1:6379/0", _always, True),            # the host-published port, when it answers
    ("redis://127.0.0.1:6379/0", _never, False),            # a CI container's own loopback: nothing there
    ("redis://127.0.0.1:9/0", _always, False),              # the dead address the lanes use
    ("redis://redis-plant.lan:6379/0", _always, False),
])
def test_targets_live_redis(url, probe, live):
    assert g.targets_live_redis(url, probe=probe) is live


@pytest.mark.parametrize("env,replaced,after", [
    ({}, g.DEFAULT_REDIS_URL, g.DEAD_REDIS_URL),                                 # unset → the default IS live
    ({"REDIS_URL": "redis://scaffold-redis:6379/0"}, "redis://scaffold-redis:6379/0", g.DEAD_REDIS_URL),
    ({"REDIS_URL": "redis://elsewhere:6379/0"}, None, "redis://elsewhere:6379/0"),
    ({"REDIS_URL": "redis://scaffold-redis:6379/0", "SCAFFOLD_ALLOW_LIVE_REDIS": "1"},
     None, "redis://scaffold-redis:6379/0"),                                     # the deliberate opt-in
])
def test_pin_dead_redis(env, replaced, after):
    env = dict(env)
    assert g.pin_dead_redis(env, probe=_never) == replaced
    assert env.get("REDIS_URL", g.DEFAULT_REDIS_URL) == after


@pytest.mark.skipif(os.getenv("SCAFFOLD_ALLOW_LIVE_REDIS"), reason="lane opted in to the live Redis")
def test_this_process_and_the_engine_settings_point_at_a_dead_redis():
    """conftest pinned it before `app` was imported, so the engine's own settings carry the dead URL — and a
    subprocess (tests/_broker_test_server.py) inherits it from the environment."""
    from app.config import settings
    assert not g.targets_live_redis(os.environ.get("REDIS_URL", g.DEFAULT_REDIS_URL))
    assert not g.targets_live_redis(settings.redis_url)


def _recipe(target: str) -> str:
    text = (REPO / "Makefile").read_text()
    m = re.search(rf"^{re.escape(target)}:.*?(?=^\S[^\n]*:)", text, re.M | re.S)
    assert m, target
    return m.group(0)


def test_unit_lanes_run_with_a_dead_redis():
    text = (REPO / "Makefile").read_text()
    line = next(l for l in text.splitlines() if l.startswith("_TEST_RUN ="))
    assert "-e REDIS_URL=$(DEAD_REDIS_URL)" in line and "-e MILVUS_URI=$(DEAD_MILVUS_URI)" in line
    assert re.search(r"^DEAD_REDIS_URL := redis://127\.0\.0\.1:9/0$", text, re.M)


def test_fuzz_api_owns_everything_it_can_write():
    r = _recipe("fuzz-api")
    run = r[r.index("docker run -d --name scaffold-fuzz"):]
    # its own database, made fresh and dropped after — never the live one
    assert "sed 's|/scaffold_engine$$|/$(FUZZ_DB_NAME)|'" in run
    assert re.search(r"FUZZ_DB_NAME \?= \w+_test$", (REPO / "Makefile").read_text(), re.M)
    assert "DROP DATABASE IF EXISTS $(FUZZ_DB_NAME)" in r and "trap cleanup EXIT" in r
    # dead Milvus / Redis / SearXNG
    for frag in ("-e MILVUS_URI=$(DEAD_MILVUS_URI)", "-e REDIS_URL=$(DEAD_REDIS_URL)", "-e SEARXNG_URL=http://127.0.0.1:9"):
        assert frag in run, frag
    # a one-off key: the operator's admin key is never read for it
    assert "API_KEY=' .env" not in r and "-e SCAFFOLD_API_KEY=$$KEY" in run and 'X-API-Key: $$KEY' in r
    # GET only unless widened, and a hard time cap
    assert "$(or $(METHODS),GET)" in r and "timeout $(or $(FUZZ_MAX_SECONDS),3600) schemathesis" in r
