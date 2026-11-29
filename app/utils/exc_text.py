"""§17.2084 — one line that names a failure, never empty.

httpx's ``ConnectError`` / ``ConnectTimeout`` / ``ReadTimeout``, ``asyncio.TimeoutError``
and ``CancelledError`` often stringify to ``""``; a probe that logged the bare
exception wrote ``ollama_connection_failed: ... error=`` (live, server engine,
2026-11-29 boot) — no way to tell refused from timed out. ``describe_exc`` always
names the type, says when the message is empty, and names the direct cause
(httpx raises ``ConnectError from httpcore.ConnectError``; ``asyncio.timeout``
raises ``TimeoutError from CancelledError``).

Deliberately free of engine imports (a host-side static test imports it). Text
comes only from ``str()`` of the exception and its cause; any URL credential in
it is masked.
"""
from __future__ import annotations

NO_MESSAGE = "<no message>"


def _mask(text: str) -> str:
    if "://" not in text:
        return text
    try:
        from app.config import mask_url_credentials
        return mask_url_credentials(text)
    except Exception:  # noqa: BLE001 — masking never costs the description
        return text


def describe_exc(exc: BaseException) -> str:
    """``Type: message`` — ``Type: <no message>`` when ``str(exc)`` is empty —
    plus `` (caused by CauseType: message)`` when the exception has a direct
    cause that says something new (§17.2087)."""
    msg = str(exc).strip()
    out = f"{type(exc).__name__}: {msg or NO_MESSAGE}"
    cause = exc.__cause__
    if cause is not None and cause is not exc:
        cmsg = str(cause).strip()
        # §17.2087 — a cause that adds nothing is dropped: httpx.ReadTimeout wraps
        # httpcore.ReadTimeout (same name, same empty text), which read
        # "ReadTimeout: <no message> (caused by ReadTimeout)". A different type
        # name, or the same name with new text, is still named.
        if type(cause).__name__ != type(exc).__name__ or (cmsg and cmsg != msg):
            out += f" (caused by {type(cause).__name__}" + (f": {cmsg})" if cmsg else ")")
    return _mask(out)
