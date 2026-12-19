"""§17.3165 — the engine's own place on the home network, read from the files its host writes.

The host's ``scaffold-lan-name`` user service (scripts/scaffold_lan_name.sh) writes ``lan.json`` every 15 s: the name
devices use (``scaffold.local``), this computer's CURRENT address (the default route's source), its network, when it
last changed. The firewall gate (scripts/scaffold_lan_gate.sh, root) writes ``gate.json`` each time it applies the
rules. The console (Settings › Network, app/routers/network.py) writes ``access.json``: who may connect. All three
live in one folder, mounted at ``SCAFFOLD_LAN_STATE_DIR`` (/var/lib/scaffold-lan) by docker-compose.lan.yml.

ONE place answers "where is the engine on the network" for everything that hands an address out:

* :func:`engine_url` — the URL by NAME (``SCAFFOLD_LAN_URL``, default ``http://scaffold.local:8000``): install
  lines, alert links, the About page. A name does not go stale when DHCP moves the host (.43 → .45 → .42, 2026-12-18).
* :func:`current_address` / :func:`address_url` — the address today, where a name cannot work (a machine with no mDNS
  resolver fetching the runner; a firewall ``--source``), and as the fallback shown beside the name.
* :func:`runner_source` — the home network (``192.0.2.0/24`` style), for a runner host's firewall allow-list: it
  survives the engine's next address change, and the runner's token + TLS pin stay the real authentication.

Everything here tolerates absence: with no folder mounted (the overlay off) the engine reports "not shared".
"""
from __future__ import annotations

import ipaddress
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from app.modules import lan_access

logger = logging.getLogger(__name__)

DEFAULT_STATE_DIR = "/var/lib/scaffold-lan"
DEFAULT_NAME = "scaffold.local"
ENGINE_PORT = 8000
#: lan.json older than this: the name service has stopped (it writes every 15 s)
STALE_AFTER_S = 120
#: an access change the gate has not applied after this long: the watcher (.path unit) is not running
PENDING_AFTER_S = 45
#: the "the engine moved" notification is sent for a change at most this old (a restart days later says nothing)
MOVED_FRESH_S = 30 * 60
UI_ROUTE = "/ui/#/settings/network"


def state_dir() -> Path:
    return Path(os.environ.get("SCAFFOLD_LAN_STATE_DIR") or DEFAULT_STATE_DIR)


def _read(name: str) -> Optional[dict]:
    try:
        with open(state_dir() / name, encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("lan_state_unreadable file=%s err=%r", name, exc)
        return None
    return doc if isinstance(doc, dict) else None


def _age_s(iso: Any, now: Optional[datetime] = None) -> Optional[float]:
    try:
        t = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - t).total_seconds()


def _ipv4(value: Any) -> str:
    try:
        ip = ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return ""
    return str(ip) if ip.version == 4 else ""


def shared() -> bool:
    """The engine is published on the home network (docker-compose.lan.yml sets ``SCAFFOLD_LAN_URL``)."""
    return bool(os.environ.get("SCAFFOLD_LAN_URL", "").strip())


def presence(now: Optional[datetime] = None) -> dict:
    """lan.json, normalized: ``present`` (the file exists), ``stale`` (not refreshed for STALE_AFTER_S)."""
    doc = _read("lan.json")
    if doc is None:
        return {"present": False, "stale": True, "name": lan_name(), "address": "", "network": "", "interface": "",
                "changed_at": None, "previous_address": None, "updated_at": None, "connected": False,
                "publisher": {"available": None, "running": False, "error": None}}
    age = _age_s(doc.get("updated_at"), now)
    pub = doc.get("publisher") if isinstance(doc.get("publisher"), dict) else {}
    net = str(doc.get("network") or "")
    try:
        net = str(ipaddress.ip_network(net)) if net else ""
    except ValueError:
        net = ""
    return {"present": True, "stale": age is None or age > STALE_AFTER_S,
            "name": str(doc.get("name") or lan_name()), "address": _ipv4(doc.get("address")), "network": net,
            "interface": str(doc.get("interface") or ""), "changed_at": doc.get("changed_at"),
            "previous_address": _ipv4(doc.get("previous_address")) or None, "updated_at": doc.get("updated_at"),
            "connected": bool(doc.get("connected", True)),
            "publisher": {"available": pub.get("available"), "running": bool(pub.get("running")),
                          "error": pub.get("error")}}


def lan_name() -> str:
    return (os.environ.get("SCAFFOLD_LAN_NAME") or DEFAULT_NAME).strip().lower()


def engine_url() -> str:
    """The URL the engine hands out: ``SCAFFOLD_LAN_URL`` (the name), or '' when the engine is not shared."""
    return os.environ.get("SCAFFOLD_LAN_URL", "").strip().rstrip("/")


def current_address() -> str:
    """This host's LAN address today: lan.json's (even when stale: still the best guess), else the deprecated
    ``SCAFFOLD_LAN_ADDRESS``. '' when neither is known."""
    return presence()["address"] or _ipv4(os.environ.get("SCAFFOLD_LAN_ADDRESS"))


def address_url(port: int = ENGINE_PORT) -> str:
    a = current_address()
    return f"http://{a}:{port}" if a else ""


def home_network() -> str:
    return presence()["network"]


def runner_source() -> str:
    """§17.3167 — what a runner host's firewall should admit the engine FROM: the home network (survives the engine's
    next DHCP move), else today's address, else ''. Never a name: ``pvesh … --source`` takes an address or a CIDR."""
    return home_network() or current_address()


def ntfy_subscribe_url() -> str:
    """The URL a phone subscribes to for the engine's notifications, by name: http://scaffold.local:8095/<topic>.
    '' unless alerts go to the bundled ntfy (``ALERT_WEBHOOK_FORMAT=ntfy``, ``http://scaffold-ntfy/<topic>``)."""
    from urllib.parse import urlparse
    from app.config import settings
    if settings.alert_webhook_format != "ntfy" or not settings.alert_webhook_url:
        return ""
    u = urlparse(settings.alert_webhook_url)
    topic = u.path.strip("/")
    if (u.hostname or "") != "scaffold-ntfy" or not topic or "/" in topic:
        return ""
    port = os.environ.get("NTFY_PORT", "8095").strip() or "8095"
    return f"http://{lan_name()}:{port}/{topic}"


# ── access.json ─────────────────────────────────────────────────────────────

def _env_allow() -> list[str]:
    raw = os.environ.get("SCAFFOLD_LAN_ALLOW", "").replace(",", " ").split()
    return [a for a in raw if a]


def access() -> dict:
    """The current list: access.json (validated), else the pre-Network-page ``SCAFFOLD_LAN_ALLOW`` as a list, else
    empty. ``source`` says which; ``error`` is set when the file exists but is invalid (the gate refuses it too)."""
    path = state_dir() / "access.json"
    if path.exists():
        try:
            return {**lan_access.load(str(path)), "source": "access.json", "error": None}
        except lan_access.AccessError as exc:
            return {"version": 1, "enabled": False, "home_network": None, "devices": [], "updated_at": "",
                    "updated_by": "", "source": "access.json", "error": str(exc)}
    devs = [{"address": a, "label": "allowed before the Network page existed (from .env)", "added_at": "",
             "added_by": ""} for a in _env_allow()]
    return {"version": 1, "enabled": bool(devs), "home_network": None, "devices": devs, "updated_at": "",
            "updated_by": "", "source": ".env" if devs else "none", "error": None}


def writable() -> bool:
    d = state_dir()
    return d.is_dir() and os.access(d, os.W_OK | os.X_OK)


class NotWritable(RuntimeError):
    """The shared folder is missing or not the engine's to write: the one-time setup has not run."""


def set_access(doc: dict, *, by: str) -> dict:
    """Validate and write access.json (atomically); the host's watcher re-applies the firewall within seconds."""
    if not writable():
        raise NotWritable("The protection is not installed yet, so the engine cannot change who may connect. "
                          "Run once on this computer: bash scripts/lan_setup.sh on (it asks for your password once).")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    doc = {**doc, "devices": [{**d, "added_at": d.get("added_at") or now} for d in doc.get("devices") or []]}
    clean = lan_access.write(str(state_dir() / "access.json"), {**doc, "version": lan_access.VERSION,
                                                                "updated_at": now, "updated_by": by})
    logger.info("lan_access_written by=%s enabled=%s devices=%d home=%s", by, clean["enabled"],
                len(clean["devices"]), clean["home_network"])
    return clean


def migrate_env_allow() -> bool:
    """§17.3166 — an older setup's ``SCAFFOLD_LAN_ALLOW`` becomes access.json once (the same devices; the gate reads
    the file from then on). False when there is nothing to move or the folder is not ours yet."""
    if (state_dir() / "access.json").exists() or not _env_allow() or not writable():
        return False
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        set_access(lan_access.initial(home_network=None, devices=_env_allow(), by="engine (moved from .env)", now=now),
                   by="engine (moved from .env)")
    except (lan_access.AccessError, OSError, NotWritable) as exc:
        logger.warning("lan_access_migration_failed err=%r", exc)
        return False
    return True


def request_republish() -> None:
    """Ask the name service to restart its publisher (it picks the request up within 15 s)."""
    if not writable():
        raise NotWritable("The engine cannot reach the name service's folder. Run once: bash scripts/lan_setup.sh on")
    (state_dir() / "republish.request").write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")


# ── the plain-language status ───────────────────────────────────────────────

def gate() -> dict:
    g = _read("gate.json")
    if g is None:
        return {"present": False}
    return {"present": True, "version": g.get("version"), "applied_at": g.get("applied_at"), "ok": bool(g.get("ok")),
            "error": g.get("error"), "enabled": bool(g.get("enabled")), "allowed": list(g.get("allowed") or []),
            "source": g.get("source")}


def _is_engine_host(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    from app.modules.engine_setup import _own_subnets
    return any(ip in net for net in _own_subnets())


def _device_allowed(addr: str, acc: dict) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if not acc.get("enabled"):
        return False
    return any(ip in ipaddress.ip_network(s, strict=False) for s in lan_access.allowed_sources(acc))


def _cmd(command: str, note: str) -> dict:
    return {"kind": "command", "command": command, "note": note}


def _button(action: str, label: str) -> dict:
    return {"kind": "button", "action": action, "label": label}


def problems(p: dict, g: dict, acc: dict, now: Optional[datetime] = None) -> list[dict]:
    """What is wrong, each with what it means for the person and what to click or run. Most severe first."""
    out: list[dict] = []
    name = p["name"]
    addr_url = f"http://{p['address']}:{ENGINE_PORT}" if p["address"] else ""
    meanwhile = f" Meanwhile devices can use {addr_url}." if addr_url else ""
    if not shared():
        return [{"code": "not_shared", "severity": "info", "title": "Not shared on your network",
                 "means": "Only this computer can use the engine. Your phone and other devices cannot reach it.",
                 "fix": _cmd("bash scripts/lan_setup.sh on",
                             "Run it once on this computer. It explains what it installs and asks for your "
                             "password one time; after that everything is managed on this page.")}]
    if not p["present"]:
        out.append({"code": "name_service_missing", "severity": "error", "title": f"{name} is not set up",
                    "means": f"Devices cannot find the engine by its name.{meanwhile}",
                    "fix": _cmd("make lan-name-install", "Starts the name service on this computer (no password).")})
    elif p["stale"]:
        out.append({"code": "name_service_stopped", "severity": "error", "title": "The name service has stopped",
                    "means": f"{name} may still point at an old address, so devices can lose the engine when "
                             f"this computer's address changes.{meanwhile}",
                    "fix": _cmd("make lan-name-install", "Restarts it (no password).")})
    else:
        pub = p["publisher"]
        if pub.get("available") is False:
            out.append({"code": "avahi_missing", "severity": "warning", "title": f"This computer cannot announce {name}",
                        "means": f"The piece that answers to {name} (avahi) is not installed, so devices must use "
                                 f"the address.{meanwhile}",
                        "fix": _cmd("bash scripts/lan_setup.sh on", "Installs it (asks for your password once).")})
        elif not pub.get("running"):
            err = str(pub.get("error") or "")
            means = (f"Another device on your network already answers to {name}." if "collision" in err.lower()
                     else f"{name} is not being announced right now.")
            out.append({"code": "name_not_published", "severity": "warning", "title": f"{name} is not announced",
                        "means": means + meanwhile + (f" (It said: {err})" if err else ""),
                        "fix": _button("republish", "Announce the name again")})
        if not p["connected"]:
            out.append({"code": "offline", "severity": "warning", "title": "This computer is not on a network",
                        "means": "It has no network connection right now; devices cannot reach the engine.",
                        "fix": None})
    if not g["present"]:
        older = bool(_ipv4(os.environ.get("SCAFFOLD_LAN_ADDRESS")))
        out.append({"code": "protection_old" if older else "protection_missing", "severity": "error",
                    "title": "Protection is the older kind" if older else "Protection is not installed",
                    "means": ("The engine's port is guarded by rules tied to an old address. Changes made on this "
                              "page cannot apply until it is switched." if older else
                              "Any device on your network can reach the engine (it still needs the key), and the "
                              "list on this page is not enforced."),
                    "fix": _cmd("bash scripts/lan_setup.sh on",
                                "Run it once on this computer; it asks for your password one time. Your allowed "
                                "devices carry over.")})
    elif not g["ok"]:
        out.append({"code": "protection_error", "severity": "error", "title": "The last change was refused",
                    "means": f"The firewall kept the previous rules: {g.get('error') or 'the list is invalid'}.",
                    "fix": {"kind": "edit", "note": "Correct the list below and save again."}})
    else:
        lag = _age_s(acc.get("updated_at"), now)
        applied = _age_s(g.get("applied_at"), now)
        if acc.get("source") == "access.json" and lag is not None and applied is not None and applied > lag \
                and lag > PENDING_AFTER_S:
            out.append({"code": "protection_pending", "severity": "warning", "title": "Your last change is not applied",
                        "means": "The watcher that applies this page's changes to the firewall is not running.",
                        "fix": _cmd("bash scripts/lan_setup.sh on", "Reinstalls it (asks for your password once).")})
    if acc.get("error"):
        out.append({"code": "access_invalid", "severity": "error", "title": "The allowed-devices list is damaged",
                    "means": f"No device is allowed until it is saved again: {acc['error']}",
                    "fix": {"kind": "edit", "note": "Save the list below to replace it."}})
    return out


def status(client_host: Optional[str] = None) -> dict:
    """The whole Settings › Network page, in one read. Read-only: the .env list is MOVED by :func:`tick` and
    lan_setup.sh, never by a view."""
    p, g, acc = presence(), gate(), access()
    name_url = engine_url() or f"http://{p['name']}:{ENGINE_PORT}"
    addr = p["address"] or current_address()
    this = _ipv4(client_host)
    return {
        "shared": shared(),
        "name": p["name"],
        "name_url": name_url,
        "address": addr,
        "address_url": f"http://{addr}:{ENGINE_PORT}" if addr else "",
        "network": p["network"],
        "interface": p["interface"],
        "changed_at": p["changed_at"],
        "previous_address": p["previous_address"],
        "name_service": {"present": p["present"], "fresh": p["present"] and not p["stale"],
                         "updated_at": p["updated_at"], "publisher": p["publisher"], "connected": p["connected"]},
        "protection": g,
        "access": acc,
        "can_change": writable(),
        "this_device": {"address": this, "is_engine_host": _is_engine_host(this) if this else False,
                        "allowed": _device_allowed(this, acc) if this else False},
        "notifications_url": ntfy_subscribe_url(),
        "problems": problems(p, g, acc),
    }


def summary() -> dict:
    """The few facts every signed-in caller may see (Settings › About)."""
    p = presence()
    addr = p["address"] or current_address()
    return {"shared": shared(), "url": engine_url() or "", "address": addr,
            "address_url": f"http://{addr}:{ENGINE_PORT}" if addr else "",
            "name_ok": bool(shared() and p["present"] and not p["stale"] and p["publisher"].get("running"))}


# ── the one notification when the host moves ───────────────────────────────

def stale_handouts(handouts: list[dict], address: str) -> list[dict]:
    """§17.3220 — the machines the engine gave its numeric address to that no longer hold the current one."""
    return [h for h in handouts or [] if str(h.get("address") or "") != address]


def moved_message(p: dict, handouts: Optional[list[dict]] = None) -> tuple[str, str]:
    url = engine_url() or f"http://{p['name']}:{ENGINE_PORT}"
    stale = stale_handouts(handouts or [], p["address"])
    if not stale:
        return ("The engine moved on your network",
                f"The engine moved to {p['address']} (it was {p['previous_address']}); {url} follows it automatically "
                f"— nothing to do.")
    # §17.3220 — a machine that could not learn the name was given the numeric address (labelled temporary, recorded
    # as a session fact by machine_truth): the one notice names each of them, with the address they still hold.
    names = ", ".join(f"{h['machine']} (job {str(h.get('job_id') or '')[:8]}, still at {h['address']})"
                      for h in stale[:10]) + (f" and {len(stale) - 10} more" if len(stale) > 10 else "")
    return ("The engine moved: re-point machines that use its old address",
            f"The engine moved to {p['address']} (it was {p['previous_address']}); {url} follows it automatically, "
            f"but these machines could not learn that name and were given the numeric address: {names}. Re-point them "
            f"to http://{p['address']}:{ENGINE_PORT}.")


async def tick(now: Optional[datetime] = None) -> dict:
    """§17.3165 — one informational alert per address change (the existing alert sinks: ntfy on this install), plus
    the one-time move of an older ``SCAFFOLD_LAN_ALLOW`` into access.json."""
    migrated = migrate_env_allow()
    if not shared():
        return {"skipped": "not shared", "migrated": migrated}
    p = presence(now)
    age = _age_s(p["changed_at"], now)
    if not (p["present"] and p["address"] and p["previous_address"] and age is not None and 0 <= age <= MOVED_FRESH_S):
        return {"moved": False, "migrated": migrated}
    from app.observability import alerts
    from app.modules import machine_truth
    stale = stale_handouts(await machine_truth.numeric_handouts(), p["address"])     # §17.3220
    title, message = moved_message(p, stale)
    res = await alerts.emit(kind="lan.address_changed", severity="warning" if stale else "info", message=message,
                            payload={"title": title, "href": UI_ROUTE, "address": p["address"],
                                     "previous_address": p["previous_address"],
                                     "machines_on_old_address": [h["machine"] for h in stale]},
                            dedup_key=f"lan.address_changed:{p['address']}:{p['changed_at']}",
                            cooldown_seconds=7 * 24 * 3600)
    return {"moved": True, "emitted": bool(res.get("emitted")), "migrated": migrated}
