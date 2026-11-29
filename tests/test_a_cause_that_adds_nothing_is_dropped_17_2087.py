"""§17.2087 — a cause that adds nothing is dropped.

httpx.ReadTimeout is raised ``from`` httpcore.ReadTimeout — same type name, same
empty text — so §17.2084's ``describe_exc`` printed
``ReadTimeout: <no message> (caused by ReadTimeout)`` (live, server engine,
2026-11-29). A cause with a different type name, or with text of its own, is
still named.
"""
from __future__ import annotations

import asyncio

import httpcore
import httpx
from httpx._transports.default import map_httpcore_exceptions

from app.utils.exc_text import describe_exc

_REQ = httpx.Request("GET", "http://ollama.test:11434/api/tags")


def _chain(outer: BaseException, inner: BaseException) -> BaseException:
    try:
        try:
            raise inner
        except BaseException as e:
            raise outer from e
    except BaseException as got:
        return got


def _real_httpx_read_timeout() -> BaseException:
    """The chain httpx itself builds (its transport maps httpcore's errors)."""
    try:
        with map_httpcore_exceptions():
            raise httpcore.ReadTimeout("")
    except httpx.ReadTimeout as e:
        return e
    raise AssertionError("httpx did not map httpcore.ReadTimeout")


def test_the_real_httpx_chain_premise():
    e = _real_httpx_read_timeout()
    assert type(e) is httpx.ReadTimeout and type(e.__cause__) is httpcore.ReadTimeout
    assert type(e).__name__ == type(e.__cause__).__name__ and str(e) == str(e.__cause__) == ""


def test_uninformative_causes_are_dropped_and_informative_ones_kept():
    got = [
        describe_exc(_real_httpx_read_timeout()),
        describe_exc(_chain(httpx.ConnectTimeout("", request=_REQ), httpcore.ConnectTimeout(""))),
        describe_exc(_chain(httpx.ConnectError("[Errno 111] Connection refused", request=_REQ),
                            httpcore.ConnectError("[Errno 111] Connection refused"))),
        describe_exc(_chain(TimeoutError(), asyncio.CancelledError())),
        describe_exc(_chain(httpx.ConnectError("", request=_REQ), OSError(111, "Connection refused"))),
        describe_exc(_chain(httpx.ReadTimeout("", request=_REQ), httpcore.ReadTimeout("timed out after 5 s"))),
        describe_exc(_chain(RuntimeError("Failed to get Milvus client"), ValueError("bad uri"))),
    ]
    assert got == [
        "ReadTimeout: <no message>",
        "ConnectTimeout: <no message>",
        "ConnectError: [Errno 111] Connection refused",
        "TimeoutError: <no message> (caused by CancelledError)",
        "ConnectError: <no message> (caused by ConnectionRefusedError: [Errno 111] Connection refused)",
        "ReadTimeout: <no message> (caused by ReadTimeout: timed out after 5 s)",
        "RuntimeError: Failed to get Milvus client (caused by ValueError: bad uri)",
    ]
