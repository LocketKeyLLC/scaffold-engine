"""§17.2309 — "Your systems": what the engine built, read off the host itself.

Live, 2026-12-11: logins were shown only on one job's Run tab; addresses, guests and services were spread
across 19 completed jobs' outputs and a free-text facts ledger kept by 3 assist sessions. Nothing answered
"what do I have, and where is it?".

Read-only and deterministic (no model): `pct list` + `qm list` through the runner's read channel, then per
running container its address (`hostname -I`) and what it listens on (`ss -tlnpH`). A guest the engine
could not read says so (`unread`) instead of looking empty (§17.2057/§17.2173: an unread guest is not a
guest running nothing). The jobs that built or changed a guest are found from step titles that name it.
Logins the engine holds for the operator are attached to the service their hint names.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Optional

from sqlalchemy import text

logger = logging.getLogger("scaffold")

_CACHE: dict[str, Any] = {"at": 0.0, "data": None}
CACHE_S = 120
_PCT_ROW = re.compile(r"^\s*(\d{3,5})\s+(\S+)(?:\s+\S+)?\s+(\S+)\s*$", re.M)          # VMID Status [Lock] Name
_QM_ROW = re.compile(r"^\s*(\d{3,5})\s+(\S+)\s+(\S+)\s", re.M)                         # VMID NAME STATUS …
_LISTEN = re.compile(r"^LISTEN\s+\S+\s+\S+\s+(?P<local>\S+)\s+\S+\s*(?:users:\((?P<users>.*)\))?\s*$", re.M)
_PROC = re.compile(r'\("(?P<proc>[^"]+)",pid=\d+')
_IPV4 = re.compile(r"\b(?!127\.)(\d{1,3}(?:\.\d{1,3}){3})\b")
_NOISE = {"sshd", "master", "systemd", "systemd-resolve", "rpcbind", "chronyd", "exim4", "dhclient"}
_NAMES_A_GUEST = re.compile(r"\b(?:container|ct|lxc|vm|guest)\s*(?:#\s*)?(\d{3,5})\b|\b(?:pct|qm)\s+\w+\s+(\d{3,5})\b", re.I)


def parse_guests(pct: str, qm: str) -> list[dict]:
    """Pure: ``[{id, kind, name, status}]`` from the two listings, ids ascending."""
    out = []
    for m in _PCT_ROW.finditer(pct or ""):
        if m.group(3).lower() != "name":
            out.append({"id": m.group(1), "kind": "container", "name": m.group(3), "status": m.group(2).lower()})
    for m in _QM_ROW.finditer(qm or ""):
        if m.group(2).lower() != "name":
            out.append({"id": m.group(1), "kind": "vm", "name": m.group(2), "status": m.group(3).lower()})
    return sorted(out, key=lambda g: int(g["id"]))


def parse_listeners(ss_text: str, ip: str = "") -> list[dict]:
    """Pure: ``[{name, port, local_only, url}]`` — one per (process, port), noise processes dropped; a port
    bound only to loopback is marked local (not reachable from the LAN) and gets no URL."""
    seen, out = set(), []
    for m in _LISTEN.finditer(ss_text or ""):
        local = m.group("local")
        host, _, port = local.rpartition(":")
        if not port.isdigit():
            continue
        loop = host.strip("[]") in ("127.0.0.1", "::1", "127.0.0.53", "127.0.0.54")
        procs = [p.group("proc") for p in _PROC.finditer(m.group("users") or "")] or ["?"]
        for proc in procs:
            if proc in _NOISE or (proc, port) in seen:
                continue
            seen.add((proc, port))
            out.append({"name": proc, "port": int(port), "local_only": loop,
                        "url": (f"http://{ip}:{port}" if ip and not loop else "")})
    # one row per port: a dual-stack listener appears twice in ss (0.0.0.0 and [::])
    by_port: dict[tuple, dict] = {}
    for s in out:
        k = (s["name"], s["port"])
        if k not in by_port or (by_port[k]["local_only"] and not s["local_only"]):
            by_port[k] = s
    return sorted(by_port.values(), key=lambda s: s["port"])


def guests_named_in(title: str) -> set[str]:
    """Pure: the guest ids a step title names ("container 111", "VM 106", "pct exec 105 …")."""
    return {a or b for a, b in _NAMES_A_GUEST.findall(title or "")}


def attach_logins(guests: list[dict], logins: list[dict]) -> list[dict]:
    """Pure: put each login under the guest whose name or service its hint names; return the unplaced ones."""
    left = []
    for lg in logins:
        hint = f"{lg.get('hint') or ''} {lg.get('name') or ''}".lower()
        home = next((g for g in guests if g["name"].lower() in hint
                     or any(s["name"].lower() in hint for s in g.get("services") or [] if len(s["name"]) > 3)), None)
        if home is not None:
            home.setdefault("logins", []).append(lg)
        else:
            left.append(lg)
    return left


async def _read(spec, command: str) -> tuple[Optional[str], str]:
    """``(output, "")`` or ``(None, why)`` — a read that did not happen is never parsed as an answer."""
    from app.modules.service_truth import _probe
    ok, out = await _probe(spec, command)
    if ok is None:
        return None, (out or "no answer")[:160]
    return out, ""


async def _container_detail(spec, g: dict) -> None:
    ip_out, why = await _read(spec, f"pct exec {g['id']} -- hostname -I")
    g["ip"] = (_IPV4.findall(ip_out or "") or [""])[0]
    ss_out, why2 = await _read(spec, f"pct exec {g['id']} -- ss -tlnpH")
    if ss_out is None:
        g["unread"] = f"its services could not be read ({why2 or why})"
        g["services"] = []
    else:
        g["services"] = parse_listeners(ss_out, g["ip"])


async def _jobs_by_guest(db) -> dict[str, list[dict]]:
    rows = (await db.execute(text(
        "SELECT j.id, j.title, j.status, COALESCE(j.completed_at, j.updated_at) AS at, n.title AS step "
        "FROM dag_nodes n JOIN jobs j ON j.id = n.job_id WHERE j.status <> 'cancelled' "
        "AND n.title ~* '(container|ct|lxc|vm|guest|pct|qm)'"))).mappings().all()
    by: dict[str, dict[str, dict]] = {}
    for r in rows:
        for gid in guests_named_in(r["step"]):
            by.setdefault(gid, {}).setdefault(str(r["id"]), {
                "id": str(r["id"]), "title": r["title"], "status": r["status"],
                "at": r["at"].isoformat() if r["at"] else None})
    return {g: sorted(js.values(), key=lambda j: j["at"] or "", reverse=True)[:4] for g, js in by.items()}


async def read_systems(db, *, refresh: bool = False) -> dict:
    """The whole picture, cached `CACHE_S` seconds (a page load must not cost ~2 reads per guest each time)."""
    if not refresh and _CACHE["data"] is not None and time.monotonic() - _CACHE["at"] < CACHE_S:
        return _CACHE["data"]
    from app.modules import assist_local_runner as _lr
    from app.modules import runner_secrets as _rs
    from datetime import datetime, timezone
    spec = await _lr.runner_spec(db)
    out: dict[str, Any] = {"read_at": datetime.now(timezone.utc).isoformat(), "runner": None,
                           "guests": [], "logins": [], "unread": []}
    logins = [{"name": s["name"], "hint": s.get("hint") or s["name"]} for s in await _rs.list_secrets(db)
              if s.get("for_operator")]
    if spec is None:
        out["unread"].append("no runner is connected, so the host could not be read")
        out["logins"] = logins
        return out
    out["runner"] = getattr(spec, "name", None) or (spec.get("name") if isinstance(spec, dict) else None)
    pct, why_p = await _read(spec, "pct list")
    qm, why_q = await _read(spec, "qm list")
    if pct is None and qm is None:
        out["unread"].append(f"the host's guest lists could not be read ({why_p or why_q})")
    guests = parse_guests(pct or "", qm or "")
    running = [g for g in guests if g["kind"] == "container" and g["status"] == "running"]
    await asyncio.gather(*(_container_detail(spec, g) for g in running))
    for g in guests:
        g.setdefault("ip", "")
        g.setdefault("services", [])
        if g["kind"] == "vm" and g["status"] == "running":
            g["unread"] = "a VM's services are read through its guest agent; not listed here yet"
    jobs = await _jobs_by_guest(db)
    for g in guests:
        g["jobs"] = jobs.get(g["id"], [])
    out["guests"] = guests
    out["logins"] = attach_logins(guests, logins)
    _CACHE.update(at=time.monotonic(), data=out)
    return out
