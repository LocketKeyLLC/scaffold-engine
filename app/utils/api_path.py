"""§17.2634 — one path-segment validator for every token-authenticated API URL.

The GitHub and Hugging Face clients carry the operator's token. Their URL
builders pasted user- or page-supplied text (a research URL's blob path, a
``github:o/r@ref`` hint, an ``hf:model/<id>``) into the request path, and httpx
removes dot-segments per RFC 3986: ``/repos/a/b/contents/../../../../repos/
own/priv/contents/secret.txt`` is sent as ``/repos/own/priv/contents/secret.txt``
with the token. Every such builder now goes through this module:

* ``safe_segments(value)`` percent-decodes ONCE, splits on ``/`` and refuses
  an empty, ``.`` or ``..`` segment, a backslash, a control character, or any
  segment outside the allow-list (``%`` is outside it, so a double-encoded
  ``%252e%252e`` is refused too);
* ``segment(value)`` is the one-segment form (no ``/`` allowed);
* ``multi_segment(value)`` re-joins the validated segments, each quoted with
  ``safe=''``;
* ``checked(path, prefix)`` resolves the built path the way httpx will and
  refuses it unless it is unchanged and still under ``prefix``.

All of them raise ``UnsafePathError`` (a ``ValueError``): the callers already
treat ``ValueError`` as a malformed reference.
"""
from __future__ import annotations

import re
from urllib.parse import quote, unquote

import httpx

__all__ = [
    "FILE_SEGMENT", "NAME_SEGMENT", "UnsafePathError",
    "checked", "multi_segment", "safe_segments", "segment",
]


class UnsafePathError(ValueError):
    """A path value that must not reach a token-authenticated API path."""


#: Owner / repo / ref / tag / HF id segments: what GitHub and the Hub allow in
#: names and refs.
NAME_SEGMENT = re.compile(r"^[A-Za-z0-9._\-+@]{1,255}$")
#: A file name inside a repository: word characters (any script), space and
#: common punctuation — never ``/``, ``\\``, ``%`` or a control character.
FILE_SEGMENT = re.compile(r"^[\w .,@+=~!#$&'()\[\]{}^-]{1,255}$")
_MAX_SEGMENTS = 64
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def safe_segments(value: str, *, pattern: re.Pattern[str] = NAME_SEGMENT,
                  max_segments: int = _MAX_SEGMENTS) -> list[str]:
    """The decoded, validated segments of ``value`` (raises UnsafePathError)."""
    if not isinstance(value, str) or not value:
        raise UnsafePathError("empty path value")
    decoded = unquote(value)
    if "\\" in decoded or _CONTROL.search(decoded):
        raise UnsafePathError(f"path value has a backslash or control character: {value!r}")
    segs = decoded.split("/")
    if len(segs) > max_segments:
        raise UnsafePathError(f"path value has more than {max_segments} segments")
    for seg in segs:
        if seg in ("", ".", ".."):
            raise UnsafePathError(f"path value has an empty or dot segment: {value!r}")
        if not pattern.match(seg):
            raise UnsafePathError(f"path segment {seg!r} is outside the allow-list")
    return segs


def segment(value: str, *, pattern: re.Pattern[str] = NAME_SEGMENT) -> str:
    """One validated segment, quoted for a URL path (no ``/`` allowed)."""
    segs = safe_segments(value, pattern=pattern, max_segments=1)
    return quote(segs[0], safe="")


def multi_segment(value: str, *, pattern: re.Pattern[str] = NAME_SEGMENT) -> str:
    """Validated segments re-joined with ``/``, each quoted with ``safe=''``."""
    return "/".join(quote(s, safe="") for s in safe_segments(value, pattern=pattern))


def checked(path: str, prefix: str) -> str:
    """``path`` when httpx would send it unchanged and under ``prefix``."""
    resolved = httpx.URL("http://api-path-check.invalid").join(path)
    raw = resolved.raw_path.decode("ascii").split("?", 1)[0]
    if raw != path.split("?", 1)[0] or not raw.startswith(prefix):
        raise UnsafePathError(f"built path {path!r} leaves {prefix!r}")
    return path
