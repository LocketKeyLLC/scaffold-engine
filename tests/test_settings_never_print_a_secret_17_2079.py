"""§17.2079 — Settings never prints a secret.

A failing test made pytest render a whole ``Settings`` repr, and it showed the
live DATABASE_URL with its password and the Ollama web-search key in plain
text: ``database_url`` / ``scheduler_jobstore_url`` / ``redis_url`` are plain
URL strings that can carry userinfo, and ``ollama_web_search_key``,
``github_token`` and ``huggingface_token`` were plain ``str``. The token fields
are now ``SecretStr``; every other value goes through ``app.config.
masked_setting`` on its way into a repr, ``/config``, the engine's field listing
or a log line.

Every value below is invented for this test. The fixture strips the Settings
env vars so no live value can reach a rendering, and every assertion names the
leaked FIELDS, never the rendered text.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

_ROOT = Path(__file__).resolve().parent.parent

MCP_SEED = json.dumps([{
    "name": "plantmcp", "transport": "streamable_http",
    "endpoint": "http://mcpuser:PlantMcpEndpointPw2079x@mcp-plant.lan:9000/mcp",
    "headers": {"Authorization": "Bearer PlantMcpHeaderTok2079x"},
    "enabled": True,
}])

#: field -> (value to plant, the secret substring that must never be shown)
PLANTED: dict[str, tuple[str, str]] = {
    "scaffold_api_key": ("PlantScaffoldApiKey2079x", "PlantScaffoldApiKey2079x"),
    "openai_api_key": ("sk-PlantOpenAiKey2079x", "PlantOpenAiKey2079x"),
    "anthropic_api_key": ("sk-ant-PlantAnthropicKey2079x", "PlantAnthropicKey2079x"),
    "huggingface_api_key": ("hf_PlantHfApiKey2079x", "PlantHfApiKey2079x"),
    "scaffold_secret_key": ("PlantFernetSecret2079x", "PlantFernetSecret2079x"),
    "ollama_web_search_key": ("PlantOllamaSearchKey2079x", "PlantOllamaSearchKey2079x"),
    "github_token": ("ghp_PlantGithubTok2079x", "PlantGithubTok2079x"),
    "huggingface_token": ("hf_PlantHfTok2079x", "PlantHfTok2079x"),
    "database_url": ("postgresql+asyncpg://plantuser:PlantDbPw2079x@db-plant.lan:5432/plantdb",
                     "PlantDbPw2079x"),
    "scheduler_jobstore_url": ("postgresql+psycopg2://jobuser:PlantJobPw2079x@jobs-plant.lan:5432/jobs",
                               "PlantJobPw2079x"),
    "redis_url": ("redis://:PlantRedisPw2079x@redis-plant.lan:6379/0", "PlantRedisPw2079x"),
    "milvus_uri": ("http://root:PlantMilvusPw2079x@milvus-plant.lan:19530", "PlantMilvusPw2079x"),
    "ollama_pool_urls": ("http://pool-a.lan:11434,http://pooluser:PlantPoolPw2079x@pool-b.lan:11434",
                         "PlantPoolPw2079x"),
    "otel_otlp_endpoint": ("https://otel-plant.lan:4318/v1/traces?api_key=PlantOtelKey2079x",
                           "PlantOtelKey2079x"),
    "alert_webhook_url": ("https://hooks.chat-plant.lan/services/T0PLANT/B0PLANT/PlantHookTok2079x",
                          "PlantHookTok2079x"),
    "mcp_servers_config": (MCP_SEED, "Plant"),  # both the header token and the endpoint pw
}
SECRETS = {f: s for f, (_, s) in PLANTED.items()}
#: what each masked URL must still show
MASKED_FORMS = {
    "database_url": "postgresql+asyncpg://plantuser:***@db-plant.lan:5432/plantdb",
    "scheduler_jobstore_url": "postgresql+psycopg2://jobuser:***@jobs-plant.lan:5432/jobs",
    "redis_url": "redis://:***@redis-plant.lan:6379/0",
    "milvus_uri": "http://root:***@milvus-plant.lan:19530",
    "ollama_pool_urls": "http://pool-a.lan:11434,http://pooluser:***@pool-b.lan:11434",
    "otel_otlp_endpoint": "https://otel-plant.lan:4318/v1/traces?api_key=***",
    "alert_webhook_url": "https://hooks.chat-plant.lan/***",
}


def _leaks(text: str, fields=SECRETS) -> list[str]:
    """The fields whose secret shows in ``text`` (names only — never the text)."""
    out = []
    for f, s in fields.items():
        if f == "mcp_servers_config":
            if "PlantMcpHeaderTok2079x" in text or "PlantMcpEndpointPw2079x" in text:
                out.append(f)
        elif s in text:
            out.append(f)
    return out


def _clean_env() -> dict[str, str]:
    from app.config import Settings
    names = {n.upper() for n in Settings.model_fields}
    return {k: v for k, v in os.environ.items() if k.upper() not in names}


@pytest.fixture
def planted(monkeypatch):
    """A Settings built from the planted values, with no live env var in play."""
    from app.config import Settings
    for k in list(os.environ):
        if k.lower() in Settings.model_fields:
            monkeypatch.delenv(k, raising=False)
    return Settings(_env_file=None, **{f: v for f, (v, _) in PLANTED.items()})


# ── renderings of the object ────────────────────────────────────────────────

def test_repr_str_and_format_never_show_a_secret(planted):
    for label, text in (("repr", repr(planted)), ("str", str(planted)), ("fstring", f"{planted}"),
                        ("fstring_r", f"{planted!r}"), ("in_a_list", repr([planted])),
                        ("in_a_dict", str({"s": planted}))):
        leaked = _leaks(text)
        assert not leaked, f"{label} shows the secret of {leaked}"


def test_masked_forms_keep_scheme_user_and_host(planted):
    text = repr(planted)
    missing = [f for f, form in MASKED_FORMS.items() if form not in text]
    assert not missing, f"repr lost the debuggable masked form of {missing}"
    assert "mcp-plant.lan:9000/mcp" in text and "plantmcp" in text


def test_a_secret_field_keeps_set_versus_unset(planted, monkeypatch):
    from app.config import Settings
    blank = Settings(_env_file=None, database_url=PLANTED["database_url"][0])
    assert "github_token=''" in repr(blank)
    assert "github_token='**********'" in repr(planted)


def test_pytest_assertion_rendering_never_shows_a_secret(planted, tmp_path):
    """The live leak: pytest rendering a failed assertion over an object that
    holds Settings. Run a real pytest in a subprocess and read its report."""
    values = {f: v for f, (v, _) in PLANTED.items()}
    (tmp_path / "test_render_2079.py").write_text(textwrap.dedent(f"""
        from app.config import Settings

        VALUES = {values!r}

        def test_render():
            s = Settings(_env_file=None, **VALUES)
            holder = {{"cfg": s, "n": 1}}
            assert holder == {{"cfg": None, "n": 1}}

        def test_render_is():
            s = Settings(_env_file=None, **VALUES)
            assert s is None
    """))
    env = _clean_env()
    env["PYTHONPATH"] = str(_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-vv", "--showlocals", "-p", "no:cacheprovider",
         "--rootdir", str(tmp_path), "-o", "addopts=", str(tmp_path / "test_render_2079.py")],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=300,
    )
    out = proc.stdout + proc.stderr
    assert "2 failed" in out, f"the rendering run did not fail as designed (rc={proc.returncode})"
    assert "Settings(" in out, "pytest did not render the Settings object"
    leaked = _leaks(out)
    assert not leaked, f"pytest's failure report shows the secret of {leaked}"
    assert MASKED_FORMS["database_url"] in out


# ── the surfaces that show settings ─────────────────────────────────────────

def test_config_endpoint_never_returns_a_secret(planted, monkeypatch):
    from fastapi.testclient import TestClient

    import app.config as cfg
    from app.main import app

    monkeypatch.setattr(cfg, "settings", planted)
    # Override the auth dependency the app REGISTERED, not `app.auth.require_api_key` as
    # importable now: tests/test_auth.py reloads app.auth, so after it runs the module's
    # function is a new object the app never registered (CI: 401 on #1252).
    auth_deps = [d.dependency for d in app.router.dependencies if d.dependency is not None]
    assert auth_deps, "the app registers no global auth dependency"
    for dep in auth_deps:
        app.dependency_overrides[dep] = lambda: "test"
    try:
        resp = TestClient(app).get("/config")
    finally:
        for dep in auth_deps:
            app.dependency_overrides.pop(dep, None)
    assert resp.status_code == 200, resp.status_code
    leaked = _leaks(resp.text)
    assert not leaked, f"/config returns the secret of {leaked}"
    fields = {f["name"]: f for f in resp.json()["fields"]}
    for name in ("github_token", "huggingface_token", "ollama_web_search_key", "scaffold_api_key"):
        assert fields[name]["value"] == "(set)", name
    assert fields["database_url"]["value"] == MASKED_FORMS["database_url"]
    assert fields["alert_webhook_url"]["value"] == MASKED_FORMS["alert_webhook_url"]


def test_engine_field_listing_never_shows_a_secret_default():
    """The engine's own field listing (handed to CodeGen prompts) shows each
    field's default — the database_url default carries a password."""
    from app.config import Settings
    from app.modules.engine_source import settings_fields
    settings_fields.cache_clear()
    listing = json.dumps(settings_fields())
    dsn_default = Settings.model_fields["database_url"].default
    pw = dsn_default.split("://", 1)[1].split("@", 1)[0].split(":", 1)[1]
    assert pw not in listing
    assert "scaffold-postgres:5432" in listing


async def test_webhook_log_lines_never_show_the_hook_token(planted, monkeypatch, caplog):
    import app.config as cfg
    from app.observability import alerts

    monkeypatch.setattr(alerts, "settings", planted)
    monkeypatch.setattr(cfg, "settings", planted)

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "hooks.chat-plant.lan":
            return httpx.Response(500, request=request)
        raise AssertionError("unexpected host")

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    monkeypatch.setattr("app.utils.http_clients.get_generic_http_client", lambda: client)
    rec = {"kind": "plant_kind", "severity": "warning", "message": "m", "payload": {}}
    with caplog.at_level(logging.WARNING, logger=alerts.logger.name):
        await alerts._post_webhook(rec, None)

    def _boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    monkeypatch.setattr("app.utils.http_clients.get_generic_http_client",
                        lambda: httpx.AsyncClient(transport=httpx.MockTransport(_boom)))
    with caplog.at_level(logging.WARNING, logger=alerts.logger.name):
        await alerts._post_webhook(rec, None)
    await client.aclose()
    text = caplog.text
    assert "alert_webhook_rejected" in text and "alert_webhook_failed" in text
    assert not _leaks(text, {"alert_webhook_url": SECRETS["alert_webhook_url"]})
    assert MASKED_FORMS["alert_webhook_url"] in text


# ── the consumers still get the real value ──────────────────────────────────

async def test_web_search_sends_the_real_key(planted, monkeypatch):
    from app.utils import web_search_supplement as wss
    monkeypatch.setattr(wss.settings, "ollama_web_search_key", planted.ollama_web_search_key)
    monkeypatch.setattr(wss, "_cooldown_until", 0.0)
    seen: dict[str, str] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization", "")
        return httpx.Response(200, json={"results": [{"title": "t", "url": "https://docs-plant.lan/a",
                                                     "content": "c"}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    monkeypatch.setattr(wss, "_client", client)
    rows = await wss.ollama_web_search("plant query")
    await client.aclose()
    assert seen["auth"] == f"Bearer {PLANTED['ollama_web_search_key'][0]}"
    assert rows and rows[0]["url"] == "https://docs-plant.lan/a"


async def test_web_search_is_off_on_an_empty_key(monkeypatch):
    from app.utils import web_search_supplement as wss
    monkeypatch.setattr(wss.settings, "ollama_web_search_key", SecretStr(""))
    monkeypatch.setattr(wss, "_get_client", lambda: (_ for _ in ()).throw(AssertionError("called")))
    assert await wss.ollama_web_search("plant query") == []


async def test_github_and_hf_clients_send_the_real_token(planted, monkeypatch):
    from app.utils import http_clients as hc
    monkeypatch.setattr(hc.settings, "github_token", planted.github_token)
    monkeypatch.setattr(hc.settings, "huggingface_token", planted.huggingface_token)
    gh, hf = hc._build_github(), hc._build_huggingface()
    try:
        assert gh.headers["authorization"] == f"Bearer {PLANTED['github_token'][0]}"
        assert hf.headers["authorization"] == f"Bearer {PLANTED['huggingface_token'][0]}"
    finally:
        await gh.aclose()
        await hf.aclose()
    monkeypatch.setattr(hc.settings, "github_token", SecretStr(""))
    monkeypatch.setattr(hc.settings, "huggingface_token", SecretStr(""))
    gh, hf = hc._build_github(), hc._build_huggingface()
    try:
        assert "authorization" not in gh.headers and "authorization" not in hf.headers
    finally:
        await gh.aclose()
        await hf.aclose()


async def test_an_empty_github_token_still_reads_as_unset(monkeypatch):
    from app.modules import gt_extractor
    from app.utils import github_ingest
    monkeypatch.setattr(gt_extractor.settings, "github_token", SecretStr(""))
    out = await gt_extractor.push_to_github(["row"], "knowledge/rows.toon", "plant")
    assert out["reason"] == "github_token not set in settings"
    assert await github_ingest.fetch_repo_discussions("o", "r", 5) == []
