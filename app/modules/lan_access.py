"""§17.3161 — who may reach the engine from the home network: the ONE file both sides read.

``access.json`` (in the LAN state directory, ``~/.cache/scaffold-ops/lan`` on the host, mounted into the orchestrator
at ``/var/lib/scaffold-lan``) is written by the engine (Settings › Network, ``app/routers/network.py``) and read by the
host's firewall gate (``scripts/scaffold_lan_gate.sh``, run as root by systemd whenever the file changes). The gate
runs this file as a script -- ``python3 -I app/modules/lan_access.py rules FILE`` -- so the validation the engine
applies before it writes is, byte for byte, the validation root applies before it builds a rule. Nothing in the file
is ever executed; every value must parse as what it claims to be, or the whole file is refused (fail closed).

Standard library only: this module runs on the host, outside the engine image.

Shape (version 1)::

    {"version": 1,
     "enabled": true,                       # false: no device may reach the engine (the key is never enough)
     "home_network": "192.168.50.0/24",      # or null: "any device on my home network" (the API key still guards it)
     "devices": [{"address": "192.168.50.25", "label": "control panel",
                  "added_at": "2026-12-18T10:00:00Z", "added_by": "admin"}],
     "updated_at": "2026-12-18T10:00:00Z", "updated_by": "admin"}
"""
from __future__ import annotations

import errno
import ipaddress
import json
import os
import stat
import sys
import tempfile
from typing import Any

VERSION = 1
MAX_DEVICES = 64
MAX_LABEL = 64
MAX_BYTES = 64 * 1024
_TOP_KEYS = {"version", "enabled", "home_network", "devices", "updated_at", "updated_by"}
_DEVICE_KEYS = {"address", "label", "added_at", "added_by"}
#: the widest network one entry may open: a /16 is already 65 534 addresses
MIN_PREFIX = 16


class AccessError(ValueError):
    """The file (or a proposed change) is not a valid access list; the message says why, in plain words."""


def _text(v: Any, what: str, limit: int = MAX_LABEL) -> str:
    if v is None:
        return ""
    if not isinstance(v, str):
        raise AccessError(f"{what} must be text")
    if len(v) > limit or any(ord(c) < 32 for c in v):
        raise AccessError(f"{what} is too long or holds control characters")
    return v


def network_of(value: Any, what: str) -> ipaddress.IPv4Network:
    """One IPv4 address or network on a PRIVATE range (a home network), at most a /16 wide."""
    if not isinstance(value, str) or not value or len(value) > 18:
        raise AccessError(f"{what} must be an IPv4 address such as 192.168.50.25")
    try:
        net = ipaddress.ip_network(value.strip(), strict=False)
    except ValueError as exc:
        raise AccessError(f"{what} '{value}' is not an IPv4 address such as 192.168.50.25") from exc
    if not isinstance(net, ipaddress.IPv4Network):
        raise AccessError(f"{what} '{value}' is not an IPv4 address")
    if net.prefixlen < MIN_PREFIX:
        raise AccessError(f"{what} '{value}' is wider than a /{MIN_PREFIX}: name the devices or your home network")
    if not net.is_private or net.is_loopback or net.is_link_local or net.is_multicast or net.network_address.is_unspecified:
        raise AccessError(f"{what} '{value}' is not an address on a home network (192.168.x.x, 10.x.x.x or 172.16-31.x.x)")
    return net


def validate(doc: Any) -> dict:
    """The normalized access list, or :class:`AccessError`. Unknown keys are refused, not ignored."""
    if not isinstance(doc, dict):
        raise AccessError("the access file is not a JSON object")
    extra = set(doc) - _TOP_KEYS
    if extra:
        raise AccessError(f"the access file has keys it should not: {', '.join(sorted(extra))}")
    if doc.get("version") != VERSION:
        raise AccessError(f"the access file is version {doc.get('version')!r}, expected {VERSION}")
    enabled = doc.get("enabled")
    if not isinstance(enabled, bool):
        raise AccessError("'enabled' must be true or false")
    home = doc.get("home_network")
    home_s = str(network_of(home, "the home network")) if home not in (None, "") else None
    devices = doc.get("devices", [])
    if not isinstance(devices, list):
        raise AccessError("'devices' must be a list")
    if len(devices) > MAX_DEVICES:
        raise AccessError(f"at most {MAX_DEVICES} devices may be listed")
    out: list[dict] = []
    seen: set[str] = set()
    for i, d in enumerate(devices, 1):
        if not isinstance(d, dict):
            raise AccessError(f"device {i} is not an object")
        bad = set(d) - _DEVICE_KEYS
        if bad:
            raise AccessError(f"device {i} has keys it should not: {', '.join(sorted(bad))}")
        net = network_of(d.get("address"), f"device {i}'s address")
        addr = str(net.network_address) if net.prefixlen == 32 else str(net)
        if addr in seen:
            continue
        seen.add(addr)
        out.append({"address": addr, "label": _text(d.get("label"), f"device {i}'s label"),
                    "added_at": _text(d.get("added_at"), f"device {i}'s added_at"),
                    "added_by": _text(d.get("added_by"), f"device {i}'s added_by", 200)})
    return {"version": VERSION, "enabled": enabled, "home_network": home_s, "devices": out,
            "updated_at": _text(doc.get("updated_at"), "updated_at"),
            "updated_by": _text(doc.get("updated_by"), "updated_by", 200)}


def load(path: str) -> dict:
    """Read and validate ``path``. :class:`AccessError` for a file that is unreadable, too large or invalid."""
    # §17.3164b — the gate reads this as ROOT from a folder the engine's container may write: never follow a link
    # (to a root-only file) and never block on a FIFO; only a regular file is an access list
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AccessError("the access file is a link, not a file") from exc
        raise AccessError(f"the access file cannot be read: {exc.strerror or exc}") from exc
    try:
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise AccessError("the access file is not a regular file")
            raw = fh.read(MAX_BYTES + 1)
    except OSError as exc:
        raise AccessError(f"the access file cannot be read: {exc.strerror or exc}") from exc
    if len(raw) > MAX_BYTES:
        raise AccessError("the access file is larger than an access list can be")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AccessError(f"the access file is not valid JSON ({exc})") from exc
    return validate(doc)


def allowed_sources(doc: dict) -> list[str]:
    """What the gate lets through: each device, plus the home network when it is on; nothing when access is off."""
    if not doc.get("enabled"):
        return []
    out = [d["address"] for d in doc.get("devices") or []]
    if doc.get("home_network"):
        out.append(doc["home_network"])
    return list(dict.fromkeys(out))


def write(path: str, doc: dict, *, mode: int = 0o664) -> dict:
    """Validate, then replace ``path`` atomically (a temp file in the same directory, renamed over it)."""
    clean = validate(doc)
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".access.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return clean


def initial(*, home_network: str | None, devices: list[str], by: str, now: str) -> dict:
    """The first access list: the listed devices (a migrated ``SCAFFOLD_LAN_ALLOW``), else ``home_network`` (a fresh
    "yes, let my devices use it": any device at home, the API key still required)."""
    devs = [{"address": a, "label": "allowed before the Network page existed (from .env)", "added_at": now,
             "added_by": by} for a in devices if a]
    return validate({"version": VERSION, "enabled": True, "home_network": None if devs else home_network,
                     "devices": devs, "updated_at": now, "updated_by": by})


def _main(argv: list[str]) -> int:
    """``rules FILE`` prints ``enabled=0|1`` then one allowed source per line; exit 2 (and the reason on stderr) when
    the file is invalid. ``check FILE`` prints nothing on success. ``init FILE HOME_NETWORK DEVICES BY`` writes the
    first list (DEVICES comma-separated; HOME_NETWORK may be empty) only when FILE does not exist yet."""
    if argv[:1] == ["init"] and len(argv) == 5:
        if os.path.exists(argv[1]):
            print("kept: the access list already exists")
            return 0
        import datetime
        now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        try:
            doc = initial(home_network=argv[2] or None, devices=[a.strip() for a in argv[3].split(",") if a.strip()],
                          by=argv[4], now=now)
            write(argv[1], doc)
        except (AccessError, OSError) as exc:
            print(f"cannot write the access list: {exc}", file=sys.stderr)
            return 2
        print("written: " + (", ".join(allowed_sources(doc)) or "no device"))
        return 0
    if len(argv) != 2 or argv[0] not in ("rules", "check"):
        print("usage: lan_access.py rules|check FILE  |  init FILE HOME_NETWORK DEVICES BY", file=sys.stderr)
        return 64
    try:
        doc = load(argv[1])
    except AccessError as exc:
        print(f"invalid access file: {exc}", file=sys.stderr)
        return 2
    if argv[0] == "rules":
        print(f"enabled={1 if doc['enabled'] else 0}")
        for src in allowed_sources(doc):
            print(src)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
