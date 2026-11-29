"""§17.2084 — a connect/probe failure is logged with text that names it.

Live (server engine, after the 2026-11-29 07:05 UTC host reboot): two warnings
carried no error at all —
``ollama_connection_failed: url=... error=`` and ``cloud_role_tags: ollama
unreachable: `` — because httpx's ConnectError / ReadTimeout and
asyncio.TimeoutError stringify to "". The shared ``describe_exc`` always names
the type; the probe sites log through it.
"""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from app import model_router
from app.modules import cloud_role_tags as crt
from app.utils.exc_text import describe_exc

_REQ = httpx.Request("GET", "http://ollama.test:11434/api/tags")


def _empty_errors() -> list[BaseException]:
    return [
        httpx.ConnectError("", request=_REQ),
        httpx.ConnectTimeout("", request=_REQ),
        httpx.ReadTimeout("", request=_REQ),
        asyncio.TimeoutError(),
        asyncio.CancelledError(),
    ]


def test_an_empty_exception_is_described_by_its_type():
    errs = _empty_errors()
    assert all(str(e) == "" for e in errs), "the premise: these stringify to nothing"
    got = [describe_exc(e) for e in errs]
    assert got == [
        "ConnectError: <no message>",
        "ConnectTimeout: <no message>",
        "ReadTimeout: <no message>",
        "TimeoutError: <no message>",
        "CancelledError: <no message>",
    ]


def test_a_message_is_kept_with_its_type():
    errs = [
        httpx.ConnectError("[Errno 111] Connection refused", request=_REQ),
        OSError("No route to host"),
        ValueError("bad payload"),
    ]
    assert [describe_exc(e) for e in errs] == [
        "ConnectError: [Errno 111] Connection refused",
        "OSError: No route to host",
        "ValueError: bad payload",
    ]


def test_the_direct_cause_is_named():
    def _chain(outer: BaseException, inner: BaseException) -> BaseException:
        try:
            try:
                raise inner
            except BaseException as e:
                raise outer from e
        except BaseException as got:
            return got

    got = [
        describe_exc(_chain(TimeoutError(), asyncio.CancelledError())),
        describe_exc(_chain(httpx.ConnectError("", request=_REQ), OSError(111, "Connection refused"))),
    ]
    assert got == [
        "TimeoutError: <no message> (caused by CancelledError)",
        "ConnectError: <no message> (caused by ConnectionRefusedError: [Errno 111] Connection refused)",
    ]


def test_a_url_credential_in_the_text_is_masked():
    e = httpx.ConnectError("cannot reach http://svc:hunter2-pw@ollama.test:11434/api/tags", request=_REQ)
    out = describe_exc(e)
    assert "hunter2-pw" not in out and "ConnectError" in out and "ollama.test" in out


class _Refusing:
    """An Ollama client whose every call raises one empty-text error."""

    def __init__(self, exc: BaseException):
        self.exc = exc

    async def get(self, url, timeout=None):
        raise self.exc

    async def post(self, url, json=None, timeout=None):
        raise self.exc


@pytest.fixture
def cloud_roles(monkeypatch):
    monkeypatch.setattr(crt, "cloud_role_tags", lambda: {"qwen3.5:397b-cloud", "kimi-k3:cloud"})
    monkeypatch.setattr(crt, "_state", {"at": 0.0, "failed": {}, "checked_at": None, "dead": {}})


@pytest.mark.parametrize("exc", _empty_errors()[:4], ids=lambda e: type(e).__name__)
async def test_cloud_role_tags_unreachable_names_the_error(cloud_roles, monkeypatch, caplog, exc):
    monkeypatch.setattr(model_router, "_get_client", lambda: _Refusing(exc))
    with caplog.at_level(logging.WARNING, logger="scaffold"):
        ensured = await crt.ensure_cloud_role_tags(force=True)
        checked = await crt.check_cloud_role_tags(force=True)
    assert ensured == {"pulled": [], "failed": {}, "skipped": True} and checked is None
    lines = [r.getMessage() for r in caplog.records if "ollama unreachable" in r.getMessage()]
    assert len(lines) == 2, lines
    name = type(exc).__name__
    for line in lines:
        assert line.rstrip().endswith(f"{name}: <no message>"), line


async def test_validate_models_unreachable_names_the_error(monkeypatch, caplog):
    seen = []
    for exc in _empty_errors()[:4]:
        monkeypatch.setattr(model_router, "_get_client", lambda exc=exc: _Refusing(exc))
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="scaffold.router"):
            assert await model_router.validate_models() is None
        seen += [r.getMessage() for r in caplog.records if "Ollama unreachable" in r.getMessage()]
    assert seen == [
        "validate_models: Ollama unreachable: ConnectError: <no message>",
        "validate_models: Ollama unreachable: ConnectTimeout: <no message>",
        "validate_models: Ollama unreachable: ReadTimeout: <no message>",
        "validate_models: Ollama unreachable: TimeoutError: <no message>",
    ]
