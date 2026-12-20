"""§17.3320 — the one way the engine parses XML it did not write.

``xml.etree.ElementTree.fromstring`` expands every entity a document declares: an SEC filing, an arXiv feed or an
SVG a model drafted can carry a ``<!DOCTYPE>`` whose entities nest (the "billion laughs") or point at a file, and the
stdlib parser builds the whole expansion in memory. ``defusedxml`` (already pinned for §17.1057) refuses any
document that declares an entity or an external DTD.

Its refusal is a ``DefusedXmlException`` (a ``ValueError``), not ``ParseError``: a caller written for the stdlib,
``except ET.ParseError``, let it escape. :func:`fromstring` turns the refusal into ``ParseError`` so every caller's
"this does not parse" branch is also its "this was refused" branch.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET

import defusedxml
import defusedxml.ElementTree as _det

ParseError = ET.ParseError


def fromstring(data: str | bytes) -> ET.Element:
    """Parse untrusted XML; a document that declares entities or a DTD raises ``ParseError`` like a malformed one."""
    try:
        return _det.fromstring(data)
    except defusedxml.DefusedXmlException as exc:
        raise ParseError(f"refused (entity expansion / external DTD): {type(exc).__name__}: {exc}") from exc
