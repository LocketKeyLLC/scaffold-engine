"""§17.2195 — two steps are the same work: ONE rule, shared by every place that asks.

Measured on the live plan (job of session 613dd1df): 30 ADD steps were near-copies of an earlier step —
"Set static IP and gateway on LXC 111's net0" three times (ADD18/27/30), "Attach the Ubuntu 22.04.3 ISO
to VM 110's ide2 CD-ROM" five times — because each state check proposed the same repair again and
`add_step` inserted it without looking. The §17.1104 reconcile found such twins only afterwards, with its
own copy of the comparison.

Two titles are twins when their words, after a machine's name is read as its id ("control-panel" →
111), overlap by at least 0.8 (Jaccard) — the §17.1104 bar — AND they name the same specific things:
"copy backend remote.js into guest 111" and "copy backend ue_settings.js into guest 111" overlap by 0.8
on words but are different files (live ADD2/ADD3, both needed).
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

TWIN_JACCARD = 0.8

#: a token that names one specific thing: a path, a file, a version, an address, a size, an id
_SPECIFIC_RE = re.compile(r"(?:[\w.-]*/[\w./-]+|[\w-]+\.[a-z0-9]{1,5}\b|\b\d[\w.:-]*)", re.I)


def machine_alias(environment: Optional[dict]) -> dict[str, str]:
    """Machine name (lowercased) → its id, from the session's system map. Empty when unknown."""
    try:
        from app.modules import assist_inventory
        smap = assist_inventory.build_system_map(environment or {})
    except Exception:
        return {}
    machines = (smap.get("machines") if isinstance(smap, dict) else None) or {}
    out = {}
    for mid, m in machines.items():
        nm = (m.get("name") or "").strip().lower() if isinstance(m, dict) else ""
        if nm:
            out[nm] = str(mid)
    return out


def _resolved(title: str, alias: Optional[dict]) -> str:
    t = (title or "").lower()
    for nm, mid in (alias or {}).items():
        if nm:
            t = t.replace(nm, mid)
    return t


def canon_words(title: str, alias: Optional[dict] = None) -> set[str]:
    return set(re.findall(r"[a-z0-9]{3,}", _resolved(title, alias)))


#: §17.3275 — a step title is a line, not a document. ``_SPECIFIC_RE`` restarts at every character of a long
#: run that ends in neither ``/`` nor ``.ext`` (quadratic: 0.2 s at 4 kB of ``-``), so the scan reads the first
#: 1,000 characters — far past any real title.
_SPECIFICS_SCAN_MAX = 1000


def _specifics(title: str, alias: Optional[dict]) -> set[str]:
    text = _resolved(title, alias).replace("~", "")[:_SPECIFICS_SCAN_MAX]
    return {m.strip(".~").lower() for m in _SPECIFIC_RE.findall(text)}


def are_twins(a: str, b: str, alias: Optional[dict] = None) -> bool:
    wa, wb = canon_words(a, alias), canon_words(b, alias)
    if not wa or not wb or len(wa & wb) / len(wa | wb) < TWIN_JACCARD:
        return False
    return _specifics(a, alias) == _specifics(b, alias)


def find_twin(title: str, steps: Iterable[dict], alias: Optional[dict] = None) -> Optional[dict]:
    """The first of ``steps`` ({node_key, title, …}) that is the same work as ``title``."""
    for st in steps:
        if are_twins(title, str(st.get("title") or ""), alias):
            return st
    return None
