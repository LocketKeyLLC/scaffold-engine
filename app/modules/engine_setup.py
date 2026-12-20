"""§17.1081 — the engine's own optional capabilities, as recipes it walks
the operator through.

Every optional capability (local runner, queue worker, reranker sidecar,
strict step rulebook, sudo on the runner) shipped OFF with a written reason
and a hand-written page telling the operator how to turn it on. That page
was the engine's job done by someone else: assist mode IS the walkthrough
product — plan → per-step guidance → paste verification → state check — and
a page beside it rots, bypasses the verification, and hides every gap the
engine would have exposed on its own setup.

So the recipes live HERE, as briefs the engine turns into a job through the
same door as any operator idea (`create_ideation_job` → Phase 1 refine →
approve with Assist → walkthrough). Each recipe also knows how to DETECT
whether it is already on, so the console shows the truth, not a checklist.
Developer-side chores (dependency PRs, CVE re-scans, CI) are deliberately
not here — they are the maintainer's, not the engine's.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy import text

from app.modules.job_state import TERMINAL_JOB_STATUSES
from app.utils.savepoint import savepoint

logger = logging.getLogger("scaffold")

# Statuses the console renders. "on"/"off" come from detection; "blocked"
# means a prerequisite recipe is off; "in_progress" means a job for it is
# still open; "manual" means the engine cannot observe it (it lives on the
# operator's other machine) and only the walkthrough can confirm it.
STATUSES = ("on", "off", "blocked", "in_progress", "manual")

# (name is historical — these are the statuses a job is NOT open in)
#: §17.1107 — one vocabulary. §17.1180 — RENAMED: this held the TERMINAL
#: statuses while being called `_OPEN_…`, and the only reader spells
#: "still open" as `status not in _OPEN_JOB_STATUSES` — a double negative
#: on an inverted name, in the one place the console's recipe status is
#: decided. Same tuple, a name that says what is in it.
_CLOSED_JOB_STATUSES = tuple(sorted(TERMINAL_JOB_STATUSES))


@dataclass(frozen=True)
class Recipe:
    id: str
    title: str
    summary: str            # one plain sentence: what you get
    why_off: str            # why it ships off, in plain words
    effort: str             # "15 min"
    brief: str              # the idea the engine refines into a plan
    requires: tuple[str, ...] = ()
    detect: Optional[Callable[..., Awaitable[tuple[str, str]]]] = field(default=None, compare=False)
    # §17.1144 — phrases an operator uses when they ask the ASSIST about this capability
    # (lower-case, matched as substrings of the message). Specific on purpose: a bare
    # 'runner' is a CI runner to the world; 'local runner' is ours.
    keywords: tuple[str, ...] = ()
    # §17.1145 — the recipe as PLAN STEPS (title, what to do), inserted into the
    # operator's own plan when they ask the assist for it. No separate job.
    steps: tuple[tuple[str, str], ...] = ()
    # §17.1147 — the engine's own check for the step carrying PROBE_MARK:
    # ``async (db) -> (ok, detail)``. Time-bounded; never touches the target
    # beyond the registered endpoint.
    probe: Optional[Callable[..., Awaitable[dict]]] = field(default=None, compare=False)


# ---------------------------------------------------------------------------
# Detection — (status, detail). Each reads the live settings + DB; none of
# them call out to the operator's other machines.
# ---------------------------------------------------------------------------

async def _detect_local_runner(db) -> tuple[str, str]:
    from app.config import settings
    from app.modules import assist_local_runner as _lr
    name = (settings.assist_local_runner_server or "").strip()
    try:
        spec = await _lr.runner_spec(db)
    except Exception as exc:
        return "off", f"registry lookup failed: {exc}"
    if spec is None:
        if name:
            return "off", f"ASSIST_LOCAL_RUNNER_SERVER={name} but no enabled MCP server of that name is registered."
        return "off", "no runner is registered — the state check asks you to paste."
    if (spec.description or "").startswith(LOCAL_RUNNER_MARK):
        return "on", f"registered by the assist as '{spec.name}' at {spec.endpoint}; a Verify state proves it answers."
    return "on", f"probes run through '{spec.name}' at {spec.endpoint or spec.command}."


PROBE_TIMEOUT_S = 8.0
TCP_TIMEOUT_S = 4.0
# ports a Proxmox host / any Linux box normally answers on — used to tell
# "the host is down" from "this one port is filtered"
_SIBLING_PORTS = (22, 8006)


async def _tcp(host: str, port: int) -> str:
    """'open' | 'refused' | 'timeout' | 'error: …' — one bounded connect."""
    import asyncio
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=TCP_TIMEOUT_S)
        w.close()
        with contextlib.suppress(OSError):   # §17.3290 — a reset on close: the connect already answered
            await w.wait_closed()
        return "open"
    except asyncio.TimeoutError:
        return "timeout"
    except ConnectionRefusedError:
        return "refused"
    except OSError as exc:
        return f"error: {exc.strerror or exc}"[:80]


async def _http_status(spec) -> Optional[int]:
    """One bounded GET with the registered headers; the status code, or None
    when nothing HTTP answered. (A GET is not a valid MCP request — any status
    but 401 means "reachable"; 401 means the token is wrong.)

    §17.2900 — it carries the runner token, so it goes through the same TLS pin as
    the MCP client (`runner_tls.client_verify`): a refused or mismatched https
    runner gets no request at all (None)."""
    import asyncio
    try:
        import httpx
        from app.modules import runner_tls
        verify = await runner_tls.client_verify(spec)
        headers = spec.headers or {}
        async with httpx.AsyncClient(timeout=TCP_TIMEOUT_S, verify=verify) as c:
            r = await asyncio.wait_for(c.get(spec.endpoint, headers={**headers, "Accept": "application/json, text/event-stream"}),
                                       timeout=TCP_TIMEOUT_S + 1)
            return r.status_code
    except Exception:
        return None


async def diagnose_runner_path(spec) -> dict:
    """§17.1148 — what stands between the engine and the runner, as facts the
    engine can establish on its own: ``{"class", "detail", "checks"}``.
    class ∈ ok | token | port_closed | port_filtered | host_down | not_runner |
    unknown. Bounded: three TCP connects (4 s each) + one tools listing (8 s).
    Live: the operator's install printed OK on pve, the engine's probe said
    "did not answer" and stopped there; the host answered on 22 and 8006 while
    8790 timed out — a filtered port, i.e. the Proxmox host firewall."""
    import asyncio
    from urllib.parse import urlparse
    u = urlparse(spec.endpoint or "")
    host, port = u.hostname or "", u.port or RUNNER_PORT
    checks: dict[str, Any] = {"host": host, "port": port}
    if not host:
        return {"class": "unknown", "detail": f"the registered endpoint {spec.endpoint!r} has no host", "checks": checks}
    checks["runner_port"] = await _tcp(host, port)
    if checks["runner_port"] != "open":
        sib = await asyncio.gather(*[_tcp(host, p) for p in _SIBLING_PORTS])
        checks["siblings"] = dict(zip(_SIBLING_PORTS, sib, strict=True))
        alive = [p for p, r in checks["siblings"].items() if r in ("open", "refused")]
        if checks["runner_port"] == "refused":
            return {"class": "port_closed", "checks": checks,
                    "detail": f"{host} refused the connection on port {port} — nothing is listening there (the service is not running)."}
        if alive:
            return {"class": "port_filtered", "checks": checks,
                    "detail": (f"{host} is reachable from the engine host (it answers on port {', '.join(str(p) for p in alive)}) "
                               f"but port {port} times out — the port is being dropped by a firewall on that host.")}
        return {"class": "host_down", "checks": checks,
                "detail": f"nothing on {host} answers from the engine host (ports {port}, {', '.join(str(p) for p in _SIBLING_PORTS)} all time out) — wrong address, or the host is down/unreachable."}
    # §17.1153 — the MCP SDK hides the HTTP status ("Server returned an error
    # response"), so a token mismatch was classed `unknown` and its repair was
    # lost (the first run of the end-to-end test caught it). One plain HTTP
    # request with the registered header settles it: the helper's guard answers
    # 401 to a wrong token before any MCP framing.
    # §17.2900 — an https:// runner: the certificate check comes before anything carries the token, and a refusal
    # names itself (a mismatched pin, or an https runner registered with no pin) instead of reading as "no answer".
    from app.modules import runner_tls
    checks["tls"] = "pinned" if getattr(spec, "tls_fingerprint", None) else (
        "off (plain http)" if runner_tls.is_unencrypted(spec) else "ca")
    try:
        await runner_tls.client_verify(spec)
    except (runner_tls.PinMismatch, ValueError) as exc:
        return {"class": "tls_pin", "checks": checks, "detail": str(exc)}
    except Exception as exc:                           # a handshake that failed outright: the probes below say why
        from app.utils.best_effort import note_swallowed
        note_swallowed("runner_diagnose_tls_handshake_failed", exc, log=logger)
    status = await _http_status(spec)
    checks["http_status"] = status
    if status == 401:
        return {"class": "token", "checks": checks,
                "detail": f"{host}:{port} answered but rejected the token — the helper that is running was started with a different --token."}
    try:
        from app.modules import mcp_client
        tools = await asyncio.wait_for(mcp_client.list_tools(spec, use_cache=False), timeout=PROBE_TIMEOUT_S)
    except asyncio.TimeoutError:
        return {"class": "unknown", "checks": checks,
                "detail": f"port {port} on {host} accepts connections but the MCP handshake did not finish within {PROBE_TIMEOUT_S:.0f} s."}
    except Exception as exc:
        raw = str(exc)
        if "401" in raw or "unauthorized" in raw.lower():
            return {"class": "token", "checks": checks,
                    "detail": f"{host}:{port} answered but rejected the token — the helper that is running was started with a different --token."}
        return {"class": "unknown", "checks": checks, "detail": _probe_failure_words(spec.endpoint or f"http://{host}:{port}/mcp/", exc)}
    names = [t.get("name") for t in tools]
    checks["tools"] = names
    if "run_readonly" in names:
        # §17.1151 — the helper's version rides its tool description; an older
        # helper refuses forms the engine now allows (live: `grep -E 'a|b'` →
        # "unparsable" three times in a row, `dpkg -l` → "mutation verb").
        desc = next((t.get("description") or "" for t in tools if t.get("name") == "run_readonly"), "")
        import re as _re
        m = _re.search(r"\(helper v([^)]+)\)", desc)
        checks["helper_version"] = m.group(1) if m else None
        want = expected_helper_version()
        if want and checks["helper_version"] != want:
            return {"class": "stale_helper", "checks": checks,
                    # §17.1204 — this used to state one cause outright ("it refuses
                    # read-only commands the engine now allows"). Not every bump is
                    # that: v17 changed only what the helper REPORTS about its own
                    # grants. The gate is build equality, so the honest detail is
                    # the mismatch and what it can cost, not a diagnosis of which.
                    "detail": (f"reached {host}:{port} as '{spec.name}', but the helper running there is "
                               f"{'version ' + checks['helper_version'] if checks['helper_version'] else 'an older build'} "
                               f"and the engine ships version {want} — not the same build, so it can refuse "
                               f"read-only forms the engine now allows, and it may not report everything the "
                               f"engine needs to refresh it without dropping a grant.")}
        return {"class": "ok", "checks": checks,
                "detail": f"reached http://{host}:{port}/mcp/ as '{spec.name}' and found its run_readonly tool"}
    return {"class": "not_runner", "checks": checks,
            "detail": f"reached {host}:{port} but it lists {names or 'no tools'} — that is not the local runner helper."}


_EXPECTED_HELPER_VERSION: Optional[str] = None


def expected_helper_version() -> Optional[str]:
    """The HELPER_VERSION in the script this engine ships (what the target
    fetches). None when the script is not in the image (nothing to compare)."""
    global _EXPECTED_HELPER_VERSION
    if _EXPECTED_HELPER_VERSION is None:
        import re as _re
        from pathlib import Path
        try:
            src = (Path(__file__).resolve().parents[2] / "scripts" / "local_runner_mcp.py").read_text()
            m = _re.search(r'^HELPER_VERSION\s*=\s*"([^"]+)"', src, _re.M)
            _EXPECTED_HELPER_VERSION = m.group(1) if m else ""
        except Exception as exc:
            # §17.1180 — this memoized "" on ANY exception, and the sentinel for
            # "not looked up yet" is also None, so one transient read error (or
            # a slimmer image without scripts/) permanently disabled the
            # `stale_helper` diagnosis for the life of the process — silently,
            # because "" reads the same as "no script shipped". Leave the cache
            # UNSET so a later call retries, and say so once.
            logger.warning("expected_helper_version_read_failed err=%r", exc)
            return None
    return _EXPECTED_HELPER_VERSION or None


def expected_helper_sha256() -> Optional[str]:
    """§17.2438 — the sha256 of the helper this engine serves at /setup/runner/local_runner_mcp.py; None when the
    script is not in the image."""
    import hashlib
    from pathlib import Path
    try:
        return hashlib.sha256((Path(__file__).resolve().parents[2] / "scripts" / "local_runner_mcp.py").read_bytes()).hexdigest()
    except Exception as exc:
        logger.warning("expected_helper_sha256_read_failed err=%r", exc)
        return None


def runner_repair_block(diag: dict, *, engine_ip: Optional[str] = None) -> str:
    """The troubleshooting the operator does on the TARGET, per failure class:
    what the engine established, ONE fenced block to paste, and what to do
    with the result. Deterministic; no model."""
    cls = diag.get("class") or "unknown"
    ch = diag.get("checks") or {}
    host, port = ch.get("host") or "<the target's IP>", ch.get("port") or RUNNER_PORT
    if cls == "ok":
        return ""
    if cls == "port_filtered":
        # §17.3167 — the engine's HOME NETWORK when known (it survives the engine's next DHCP move; an address went
        # stale at every move), else its address, else the target's /24 (the token + TLS pin still guard the port).
        # Only an address or a CIDR: `pvesh --source` takes no name (a learned engine URL can be scaffold.local).
        src = engine_ip if _is_ipv4_source(engine_ip) else (
            ".".join(str(host).split(".")[:3]) + ".0/24" if str(host).count(".") == 3 else "0.0.0.0/0")
        cmd = ("pve-firewall status; ss -tlnp | grep {port}\n"
               "pvesh create /nodes/$(hostname)/firewall/rules --type in --action ACCEPT --proto tcp --dport {port} "
               "--source {src} --enable 1 --comment 'scaffold local runner'\n"
               "sleep 3; pve-firewall status").format(port=port, src=src)
        return (f"**What I checked from the engine host:** {diag['detail']}\n\n"
                f"On Proxmox that is the host firewall. This opens port {port} to {src} only (the helper still requires "
                f"the token), then shows the firewall state:\n\n```bash\n{cmd}\n```\n\n"
                f"If `pve-firewall status` says **disabled**, the drop is elsewhere — paste the output of "
                f"`iptables -S INPUT | head -20; nft list ruleset 2>/dev/null | grep -n {port}` instead.\n\n"
                f"Paste what it printed here and I re-check the connection right away.")
    if cls == "tls_pin":
        cmd = "openssl x509 -in /etc/scaffold-runner/tls.crt -noout -fingerprint -sha256"
        return (f"**What I checked from the engine host:** {diag['detail']}\n\n"
                f"On the target, this prints the certificate the runner serves:\n\n```bash\n{cmd}\n```\n\n"
                f"If it is the runner's own certificate, register that fingerprint (Settings → Machines, "
                f"\"TLS fingerprint\"); if it differs from what the runner's install printed, something else is "
                f"answering on {host}:{port}.")
    if cls == "port_closed":
        cmd = f"systemctl status local-runner-mcp --no-pager; journalctl -u local-runner-mcp -n 20 --no-pager; ss -tlnp | grep {port}"
        return (f"**What I checked from the engine host:** {diag['detail']}\n\n"
                f"On the target, this shows whether the service is running and why it stopped:\n\n```bash\n{cmd}\n```\n\n"
                f"Paste what it printed here and I re-check the connection right away.")
    if cls == "host_down":
        cmd = "hostname; ip -4 -brief addr; systemctl is-active local-runner-mcp"
        return (f"**What I checked from the engine host:** {diag['detail']}\n\n"
                f"The engine has this runner registered at **{host}**. On the target, confirm its address and that "
                f"the service is up:\n\n```bash\n{cmd}\n```\n\n"
                f"Paste what it printed here. If the address differs from {host}, tell me the right one and I re-register the runner.")
    if cls == "stale_helper":
        cmd, kept = repair_install_line(ch)
        return (f"**What I checked from the engine host:** {diag['detail']}\n\n"
                f"Refresh it with one line — same token, and {kept}:\n\n```bash\n{cmd}\n```\n\n"
                f"Paste its last line here and I re-check right away.")
    if cls == "token":
        cmd, kept = repair_install_line(ch)
        return (f"**What I checked from the engine host:** {diag['detail']}\n\n"
                f"Re-run the install with the token the engine registered — {kept}:\n\n```bash\n{cmd}\n```\n\n"
                f"Paste its last line here and I re-check the connection right away.")
    if cls == "not_runner":
        return (f"**What I checked from the engine host:** {diag['detail']}\n\n"
                f"Something else is listening on port {port} of {host}. On the target, this shows what holds the port "
                f"and whether the runner service is up:\n\n```bash\nss -tlnp | grep {port}; systemctl status "
                f"local-runner-mcp --no-pager\n```\n\nPaste what it printed here and I re-check the connection right away.")
    cmd = f"systemctl status local-runner-mcp --no-pager; journalctl -u local-runner-mcp -n 20 --no-pager; ss -tlnp | grep {port}"
    return (f"**What I checked from the engine host:** {diag.get('detail') or 'the connection failed'}\n\n"
            f"On the target:\n\n```bash\n{cmd}\n```\n\nPaste what it printed here and I re-check the connection right away.")


def _is_ipv4_source(value: Optional[str]) -> bool:
    """An IPv4 address or network, as a firewall ``--source`` takes it."""
    import ipaddress
    try:
        return ipaddress.ip_network(str(value or ""), strict=False).version == 4
    except ValueError:
        return False


async def probe_local_runner(db) -> dict:
    """§17.1147/1148 — the engine's half of 'Verify the engine reaches the
    runner': ``{"ok", "detail", "class", "repair"}``. Bounded; never touches
    the target beyond the registered endpoint."""
    from app.modules import assist_local_runner as _lr
    try:
        spec = await _lr.runner_spec(db)
    except Exception as exc:
        return {"ok": False, "class": "unknown", "detail": f"registry lookup failed: {exc}", "repair": ""}
    if spec is None:
        return {"ok": False, "class": "unregistered", "repair": "",
                "detail": "no runner is registered on the engine side (ask me for the local runner again and answer yes)."}
    diag = await diagnose_runner_path(spec)
    diag.setdefault("checks", {})
    try:                                   # §17.2313 — the page's "Connected" reads this same answer
        from app.modules import runner_reach as _reach
        _reach.record(spec, diag.get("class"), diag.get("detail") or "")
    except Exception as exc:
        logger.warning("runner_reach_record_failed err=%r", exc)
    try:                                   # §17.1185 — a probe is the moment to re-read the write policy
        from app.modules import assist_supervised as _sw
        _sw.clear_policy_cache(spec.name)
        # §17.1204 — a STALE helper still answers, and what it answers is the
        # only record of what that machine is set up with. Reading it only on
        # `ok` is why the refresh line could not carry the grants forward.
        _asked = diag.get("class") in ("ok", "stale_helper")
        _pol = await _sw.write_policy(spec, use_cache=False) if _asked else None
        diag["checks"]["writes"] = _pol
        # §17.1204 — and the FULL answer, because `writes` is None both for a
        # runner that holds nothing and for one that never replied. The repair
        # line must not read the first as the second: "it holds nothing" is an
        # answer, and falling back to the plan for it grants prefixes the
        # operator never approved.
        diag["checks"]["runner_setup"] = await _sw.runner_setup(spec) if _asked else None
        if _pol:
            diag["detail"] = (diag.get("detail") or "") + (f" Supervised writes: {len(_pol['allow'])} allowed prefix(es)"
                                                          f"{' as root' if _pol['sudo'] else ''}: " + "; ".join(_pol["allow"][:8]) + ".")
    except Exception as exc:
        logger.warning("runner_probe_write_policy_failed err=%r", exc)
    diag["checks"]["token"] = (spec.headers or {}).get("X-Runner-Token") if isinstance(spec.headers, dict) else None
    diag["checks"]["script_url"] = RUNNER_SCRIPT_FALLBACK_URL
    # §17.1204 — the fallback when the runner cannot tell us what it holds (a
    # rejected token answers nothing): what this operator's plan needs, which is
    # what the connection page recommends. Better than a line that grants none.
    try:
        diag["checks"]["plan_grants"] = {
            "allow": [p["prefix"] for p in await prefixes_needed(db) if p.get("prefix")],
            "sudo_allow": [p["prefix"] for p in await read_prefixes_needed(db) if p.get("prefix")],
        }
    except Exception as exc:
        logger.warning("runner_probe_plan_grants_failed err=%r", exc)
    from app.modules import lan_presence
    engine_ip = lan_presence.runner_source() or None      # §17.3167 — the home network, from the host's lan.json
    if not engine_ip:
        try:
            engine_ip = await _engine_ip_from_sessions(db)
        except Exception:
            engine_ip = None
    return {"ok": diag["class"] == "ok", "class": diag["class"], "detail": diag["detail"],
            "checks": diag.get("checks") or {}, "repair": runner_repair_block(diag, engine_ip=engine_ip)}


async def _engine_ip_from_sessions(db) -> Optional[str]:
    """The engine's LAN address, when any session learned it (§17.1146
    remember_engine_url). None on this host (the API binds to 127.0.0.1).

    §17.2438 — the configured URL first; a learned one only when its host is on the trusted list."""
    from urllib.parse import urlparse
    url = configured_engine_url()
    if not url:
        row = (await db.execute(text("""
            SELECT metadata->'environment'->>'engine_url' AS u FROM assist_sessions
             WHERE metadata->'environment'->>'engine_url' IS NOT NULL ORDER BY updated_at DESC LIMIT 1
        """))).mappings().first()
        url = trusted_engine_url((row or {}).get("u") or "")
    host = urlparse(url).hostname if url else None
    return host if host and not _url_is_local(f"http://{host}") else None



def _probe_failure_words(where: str, exc: BaseException) -> str:
    """§17.1147b — live: the first probe printed ``ConnectTimeout: `` (an empty
    message). A transport failure is said in the operator's words: what is
    listening where, and what to check."""
    raw = str(exc)
    low = raw.lower()
    if "connecttimeout" in low or "timed out" in low or "timeout" in low:
        return (f"nothing answered at {where} within a few seconds — the service is not running yet, or port "
                f"{RUNNER_PORT} is not reachable from the engine host.")
    if "refused" in low or "connecterror" in low or "connection error" in low:
        return f"{where} refused the connection — nothing is listening on port {RUNNER_PORT} there yet."
    if "401" in raw or "unauthorized" in low:
        return f"{where} answered but rejected the token — the running helper was started with a different --token; re-run the install line."
    tail = raw.split(":")[-1].strip() or raw.strip()
    return f"{where}: {tail[:200] or exc.__class__.__name__}"


async def _write_prefix_hint(db) -> str:
    """§17.1189 — the recipe asks the operator to "list the prefixes this
    plan's steps need". The engine can read them off the plan, so the status
    line says which ones, rather than leaving them to a generic example.
    Deterministic and DB-only: a detector never calls out to their machines."""
    try:
        allowed = await _plan_write_prefixes(db)
        if not allowed:
            return ""
        return (f" Your open plan's remaining hands-on steps need {len(allowed)}: "
                + ", ".join(f"`{p}`" for p in allowed[:8])
                + " (GET /setup/runner/write_prefixes for the steps behind each).")
    except Exception as exc:
        logger.warning("write_prefix_hint_failed err=%r", exc)
        return ""


async def _detect_runner_writes(db) -> tuple[str, str]:
    """§17.1185 — the supervised write channel: on when the registered runner
    exposes run_supervised with a non-empty allow-list."""
    st, _ = await _detect_local_runner(db)
    if st != "on":
        return "blocked", "Turn on the local runner first."
    # Detectors never call out to the operator's machines: this reads what the
    # engine last learned (the assist view asks the runner when it mounts).
    try:
        from app.modules import assist_local_runner as _lr
        from app.modules import assist_supervised as _sw
        spec = await _lr.runner_spec(db)
        known, pol = _sw.cached_policy(spec) if spec is not None else (False, None)
    except Exception as exc:
        return "off", f"could not read the runner's write policy: {exc}"
    if not known:
        return "manual", ("not checked yet — the engine reads the runner's write policy when a walkthrough loads; "
                          "open one, or this recipe's verify step." + await _write_prefix_hint(db))
    if pol:
        return "on", (f"the engine may run {len(pol['allow'])} approved command prefix(es) on the runner's machine, "
                      f"each block only after you approve it{' (as root)' if pol['sudo'] else ''}: " + "; ".join(pol["allow"][:8]))
    return "off", ("the runner was installed without --write-allow — it runs read-only checks only."
                   + await _write_prefix_hint(db))


async def _detect_runner_secrets(db) -> tuple[str, str]:
    """§17.1191 — does the runner hold values the engine can reference by name?

    Like every detector this reads only what the engine already learned (the
    cached write policy); it never calls out to the operator's machines. The
    policy reports NAMES only — a value never leaves the target."""
    st, _ = await _detect_runner_writes(db)
    if st in ("blocked", "manual"):
        return ("blocked", "Open the supervised write channel first.") if st == "blocked" else \
               ("manual", "not checked yet — the engine reads the runner's policy when a walkthrough loads.")
    try:
        from app.modules import assist_local_runner as _lr
        from app.modules import assist_supervised as _sw
        spec = await _lr.runner_spec(db)
        known, pol = _sw.cached_policy(spec) if spec is not None else (False, None)
    except Exception as exc:
        return "off", f"could not read the runner's policy: {exc}"
    names = list((pol or {}).get("secrets") or [])
    if names:
        return "on", ("the runner can supply " + ", ".join(f"`${n}`" for n in names[:8])
                      + " to a command you approve — the engine never sees the values.")
    return "off", ("no secrets file on the runner — a step needing a password cannot be run for you, "
                   "and the engine will not ask you to type one.")


async def _detect_runner_sudo(db) -> tuple[str, str]:
    st, _ = await _detect_local_runner(db)
    if st != "on":
        return "blocked", "Turn on the local runner first."
    return "manual", "Lives on the runner's machine (sudoers + --sudo-allow); the walkthrough confirms it with `sudo -n`."


async def _detect_queue(db) -> tuple[str, str]:
    from app.config import settings
    if settings.queue_enabled:
        return "on", f"the queue worker owns the background chores (cleanup on {settings.queue_cleanup_cron})."
    return "off", "background chores run inside the engine process."


async def _detect_reranker(db) -> tuple[str, str]:
    from app.config import settings
    if (settings.reranker_backend or "local").lower() in ("http", "tei"):
        return "on", f"re-ranking runs in the sidecar at {settings.reranker_url}."
    return "off", "re-ranking runs inside the engine process (~6 s per query, CPU-bound)."


async def _detect_fsm_strict(db) -> tuple[str, str]:
    from app.config import settings
    if settings.assist_step_fsm_strict:
        return "on", "illegal step moves are refused."
    return "off", "illegal step moves are logged (step_fsm_violation) and allowed."


# ---------------------------------------------------------------------------
# The recipes. Briefs are written as the operator's own idea: concrete
# machines, paths, ports and names, so refine → research → plan has facts to
# stand on instead of guessing them. They are the only place these facts
# live; the console renders them and the job carries them.
# ---------------------------------------------------------------------------

_ENGINE_HOST = ("The engine host is this machine: the repo is at ~/scaffold-engine, the engine answers at "
                "http://localhost:8000, its settings live in ~/scaffold-engine/.env (restart after editing with: "
                "cd ~/scaffold-engine && docker compose up -d scaffold-orchestrator), and the API key is the "
                "SCAFFOLD_API_KEY value in that file, sent as the X-API-Key header.")

# §17.1147 — a step carrying this line is checked BY THE ENGINE when the operator
# opens it (render_recipe_guide runs the recipe's probe and reports the result).
PROBE_MARK = "_The engine checks this itself when you open the step._"

RECIPES: tuple[Recipe, ...] = (
    Recipe(
        id="local_runner",
        keywords=("local runner", "local-runner", "scaffold runner", "the runner on", "run its own checks", "run its own commands", "state check run", "stop asking me to paste", "verify state paste", "local_runner_mcp"),
        steps=(
            ("Install the engine's local runner helper on {target_host}",
             "On {target_host} ({target_user}@{target_host}, this same shell), paste this one line. It downloads the "
             "helper and installs it as the service local-runner-mcp on port {runner_port}, with the token the engine "
             "already generated for it (the helper makes its own Python environment under /opt/scaffold-runner and "
             "installs python3-venv first if the box lacks it). The token {token} is the one the engine registered "
             "under the name {runner_name} for {target_ip}:{runner_port}; the line below already carries it.\n"
             "```bash\n"
             "{fetch_runner} && python3 /tmp/local_runner_mcp.py --install "
             "--port {runner_port} --token {token}\n"
             "```\n"
             "Done when the last line printed starts with OK: local runner active. If it starts with FAILED:, paste "
             "everything it printed."),
            ("Verify the engine reaches the runner",
             "Nothing to type: the engine already registered this runner as {runner_name} at "
             "http://{target_ip}:{runner_port}/mcp/ with that token, and it checks the connection itself when you open "
             "this step. Done when the step reports that it reached the runner and found its run_readonly tool; from "
             "then on Verify state runs the read-only checks through {runner_name} instead of asking you to paste, and "
             "every command it runs is recorded in this transcript marked [local-runner]. If the check fails, paste "
             "the output of: systemctl status local-runner-mcp --no-pager; journalctl -u local-runner-mcp -n 20 --no-pager\n"
             + PROBE_MARK),
        ),
        title="Let the state check run its own commands",
        summary="Verify state runs its read-only checks through a small helper on the target machine instead of asking you to paste.",
        why_off="The engine's rule is that it never touches your machine; this is the one fenced exception, and only you can open it.",
        effort="30 min",
        requires=(),
        detect=_detect_local_runner,
        probe=probe_local_runner,
        brief=(
            "Set up the scaffold-engine local runner so the assist state check can execute its own read-only "
            "probes instead of asking me to paste command output.\n\n"
            + _ENGINE_HOST + "\n\n"
            "The TARGET machine is the one my plans are about (ask me for its IP/hostname and the user I log in as). "
            "Steps:\n"
            "1. On the target machine: copy ~/scaffold-engine/scripts/local_runner_mcp.py from the engine host "
            "(scp is fine), create a Python venv (python3 -m venv ~/runner-venv), install \"mcp>=2.0\" uvicorn "
            "starlette into it, choose a long random secret token, and start the helper with: "
            "~/runner-venv/bin/python local_runner_mcp.py --host 0.0.0.0 --port 8790 --token <secret>. "
            "It must keep running after I log out (a systemd service or nohup is fine). Only the engine host "
            "needs to reach port 8790.\n"
            "2. On the engine host: register it with POST http://localhost:8000/mcp/servers (header X-API-Key) "
            "and JSON body {\"name\":\"pve-runner\",\"transport\":\"streamable_http\","
            "\"endpoint\":\"http://<target-ip>:8790/mcp/\",\"headers\":{\"X-Runner-Token\":\"<secret>\"}}. "
            "Then GET http://localhost:8000/mcp/servers/pve-runner/tools must list a tool named run_readonly.\n"
            "3. On the engine host: add the line ASSIST_LOCAL_RUNNER_SERVER=pve-runner to ~/scaffold-engine/.env, "
            "restart the engine, and confirm curl -s localhost:8000/health reports \"healthy\".\n"
            "4. Verify: in an assist session press Verify state; the reply must say \"Running N read-only checks "
            "through your local runner (pve-runner)\" instead of asking me to paste.\n"
            "The helper refuses anything that is not read-only; nothing here changes the target machine."
        ),
    ),
    Recipe(
        id="runner_writes",
        steps=(
            ("Decide which commands the engine may run on {target_host} with your approval",
             "The engine can carry out a step's commands on {target_host} itself — but only commands whose FIRST WORDS are "
             "on a list you write, and only after you approve each block in the walkthrough. List the prefixes this plan's "
             "steps need (typical on a Proxmox host: apt-get install, pct set, pct start, qm set, qm start, systemctl restart, "
             "systemctl enable, tee -a /etc/). A prefix ending in / allows any path under it. Never put a shell, an "
             "interpreter or rm on the list. Done when you have the list."),
            ("Re-run the runner install with the write list",
             "On {target_host} ({target_user}@{target_host}), paste the install line again with your prefixes appended — "
             "same token, the installer replaces the running service and writes /etc/sudoers.d/scaffold-runner-writes for "
             "exactly those commands (validated with visudo):\n"
             "```bash\n"
             "{fetch_runner} && python3 /tmp/local_runner_mcp.py --install "
             "--port {runner_port} --token {token} --write-allow \"apt-get install\" \"pct set\" \"tee -a /etc/\"\n"
             "```\n"
             "Done when the last line printed starts with OK: and ends with 'supervised writes for N approved prefix(es)'."),
            ("Verify the engine sees the write channel",
             "Nothing to type: the engine checks the runner's write policy itself when you open this step. Done when it "
             "reports the prefixes you allowed. From then on a ▶ Run button appears on each command block in the "
             "walkthrough; pressing it shows the exact commands and asks you to approve them, and every run is recorded "
             "in this transcript marked [local-runner].\n" + PROBE_MARK),
        ),
        keywords=("write channel", "supervised write", "run approved commands", "engine run the commands", "run it for me",
                  "write-allow", "let the engine do it", "engine do the step"),
        title="Let the engine run approved commands",
        summary="The engine carries out a step's commands on your machine itself — only commands on a list you wrote, each block only after you approve it.",
        why_off="Writing to your machine is your decision, per machine and per command prefix; nothing is allowed until you list it.",
        effort="20 min",
        requires=("local_runner",),
        detect=_detect_runner_writes,
        probe=probe_local_runner,
        brief=(
            "Let the scaffold-engine local runner (already running on my target machine on port 8790 as an unprivileged "
            "user) run a short list of command PREFIXES with my per-block approval, so the engine can carry out the plan's "
            "steps on the machine itself instead of handing me every command to paste.\n\n"
            "Re-run the one-paste install on the target with --write-allow \"<prefix>\" … appended (same token); the "
            "installer writes /etc/sudoers.d/scaffold-runner-writes for exactly those commands. Ask me which prefixes "
            "I want before running anything. Verify by opening the walkthrough: a ▶ Run button appears on command blocks."
        ),
    ),
    Recipe(
        id="runner_secrets",
        steps=(
            ("Decide which values the runner should hold",
             "A step that needs a password, an API token or a key cannot be run for you today: the engine will not "
             "take a secret, because a value it holds would end up in the command it sends, in the runner's log on "
             "{target_host}, and in that machine's process table. Instead the value stays on {target_host} and the "
             "engine only ever writes its NAME. List the names this plan needs (SCREAMING_SNAKE_CASE, e.g. "
             "DB_PASSWORD, API_TOKEN). Done when you have the list."),
            ("Write them into a file only the runner can read",
             "On {target_host}, as root, create the file with one NAME=value per line and lock it down — the runner "
             "refuses a file any other user can read:\n"
             "```bash\n"
             "install -d -m 700 -o {runner_user} -g {runner_user} /etc/scaffold-runner\n"
             "install -m 600 -o {runner_user} -g {runner_user} /dev/null /etc/scaffold-runner/secrets.env\n"
             "sudo -u {runner_user} tee -a /etc/scaffold-runner/secrets.env\n"
             "```\n"
             "Type each NAME=value line after the last command, then press Ctrl-D. Done when "
             "`ls -l /etc/scaffold-runner/secrets.env` shows `-rw------- {runner_user} {runner_user}`. "
             "Do NOT paste the file's contents back here — the engine does not want the values."),
            ("Re-run the install with the secrets file",
             "On {target_host}, paste the install line again with your write list AND the secrets file appended — "
             "same token; the installer replaces the running service:\n"
             "```bash\n"
             "{fetch_runner} && python3 /tmp/local_runner_mcp.py --install "
             "--port {runner_port} --token {token} --write-allow \"<your prefixes>\" "
             "--secrets-file /etc/scaffold-runner/secrets.env\n"
             "```\n"
             "Done when the last line printed starts with OK:."),
            ("Verify the engine sees the names and not the values",
             "Nothing to type: the engine reads the runner's policy itself when you open this step. Done when it "
             "lists the NAMES you wrote and nothing else. From then on a runbook that needs one of them uses "
             "`$NAME`, the runner expands it at the moment it runs, and the value never reaches the engine, this "
             "transcript, the runner's log line or the process table.\n" + PROBE_MARK),
        ),
        keywords=("runner secret", "secrets file", "api token", "a password for a step", "credential store",
                  "keep my password", "secret the engine can use", "password wallet", "store a password"),
        title="Let the engine use a secret you keep on your machine",
        summary="A step that needs a password can be run for you — the value stays on your machine and the engine only writes its name.",
        why_off="A secret the engine holds would end up in the command it sends, the runner's log and the process table; this keeps it on the machine that needs it.",
        effort="15 min",
        requires=("runner_writes",),
        detect=_detect_runner_secrets,
        probe=probe_local_runner,
        brief=(
            "Let the scaffold-engine local runner supply named secrets to commands I approve, so a step that needs a "
            "password or an API token can be carried out without the engine ever holding the value.\n\n"
            "The values go in a KEY=VALUE file on the target machine that only the runner's service account can read "
            "(mode 0600), and the helper is re-installed with --secrets-file pointing at it. The engine learns only "
            "the NAMES: a runbook then writes $NAME, and the runner injects the value as an environment variable at "
            "the moment it runs the approved command. Ask me which names I need before writing anything, and never "
            "ask me to paste a value into this conversation."
        ),
    ),
    Recipe(
        id="runner_sudo",
        steps=(
            ("Decide which read-only commands the runner may run as root",
             "List the exact commands the state check needs root for on {target_host} (typical on Proxmox: pct config, "
             "qm config, pvesm status, nginx -t). Find each one's full path with: which pct qm pvesm nginx. Done when you have "
             "the list with full paths."),
            ("Write the sudoers rule for the runner's service account",
             "On the target machine, as root: sudo visudo -f /etc/sudoers.d/scaffold-runner and add ONE line of the form "
             "{runner_user} ALL=(root) NOPASSWD: /usr/sbin/pct config *, /usr/sbin/qm config *, /usr/sbin/pvesm status "
             "— full paths, one entry per command, a trailing * only where arguments follow. The account is "
             "{runner_user} (the unprivileged system user the helper's systemd unit runs as, §17.1171) — NOT your login "
             "user. Done when visudo saves without a syntax error and "
             "sudo -u {runner_user} sudo -n /usr/sbin/pvesm status prints output, not a password prompt."),
            ("Restart the helper with the matching allow-list",
             "On the target machine restart local_runner_mcp.py with the same --host/--port/--token plus "
             "--sudo-allow \"pct config\" \"qm config\" \"pvesm status\" (the same commands as the sudoers line). "
             "Done when a Verify state in this session shows those probes as confirmed or contradicted instead of unknown."),
        ),
        keywords=("runner sudo", "sudo for the runner", "runner administrator", "runner root", "sudo-allow", "runner as root"),
        title="Give the runner administrator rights for specific commands",
        summary="Checks that need root (nginx -t, pct config …) stop coming back as 'unknown'.",
        why_off="Root access is a decision for the machine's owner; the runner is unprivileged until you list exact commands.",
        effort="20 min",
        requires=("local_runner",),
        detect=_detect_runner_sudo,
        brief=(
            "Allow the scaffold-engine local runner (already running on my target machine on port 8790 as an "
            "unprivileged user) to run a short list of READ-ONLY commands as root, so state-check probes like "
            "'nginx -t' and 'pct config <id>' return real output instead of 'a password is required'.\n\n"
            "Two things must agree on the target machine: (a) a sudoers rule for the SERVICE ACCOUNT the helper "
            "runs as — that is scaffold-runner, the unprivileged system user its systemd unit names (§17.1171), not "
            "my login user — written with sudo visudo -f /etc/sudoers.d/scaffold-runner, one line of the form "
            "scaffold-runner ALL=(root) NOPASSWD: /usr/sbin/nginx -t, /usr/sbin/pct config * — full paths (find them "
            "with which nginx), one entry per command, a trailing * only where arguments follow; and (b) the helper "
            "restarted with the matching allow-list, by re-running the one-paste install with "
            "--sudo-allow \"nginx -t\" \"pct config\" appended. Ask me which commands I want "
            "before writing the rule.\n"
            "Verify on the target machine that sudo -u scaffold-runner sudo -n nginx -t prints nginx's 'syntax is ok' "
            "lines and not a password prompt. Anything not on the list still runs unprivileged and the helper says so "
            "in its output."
        ),
    ),
    Recipe(
        id="queue_worker",
        steps=(
            ("Create the queue's tables and run one chore through it",
             "On the engine host in ~/scaffold-engine: make queue-schema (safe to repeat), then make queue-once. Done when "
             "every line of the one-shot worker ends with 'ended with status: Success' (the weekly model self-evaluation "
             "can take over ten minutes if it decides it is due)."),
            ("Switch the engine to the queue worker",
             "Add QUEUE_ENABLED=true to ~/scaffold-engine/.env, then: docker compose --profile queue up -d queue and "
             "docker compose up -d scaffold-orchestrator. Done when docker logs scaffold-orchestrator --since 2m 2>&1 | "
             "grep -c delegated_to_queue prints 2 and docker logs scaffold-queue --since 5m shows the worker starting. "
             "Rollback: QUEUE_ENABLED=false, restart the engine, docker compose --profile queue stop queue."),
        ),
        keywords=("queue worker", "procrastinate queue", "background chores", "queue_enabled"),
        title="Move background chores to the queue worker",
        summary="Cleanup, health evaluations, the weekly model self-evaluation and stuck-turn closing run in a separate container with retries and a record of every run.",
        why_off="A second container is a deployment decision; the in-process loops work and the queue path was proven but is new.",
        effort="20 min",
        requires=(),
        detect=_detect_queue,
        brief=(
            "Move scaffold-engine's background chores onto its procrastinate queue worker.\n\n"
            + _ENGINE_HOST + "\n\n"
            "Steps, all on the engine host in ~/scaffold-engine:\n"
            "1. make queue-schema — creates the queue's own tables in the composed Postgres (safe to repeat).\n"
            "2. make queue-once — defers the cleanup sweep once and runs a one-shot worker; every line must end "
            "with 'ended with status: Success'. Note the weekly model self-evaluation task makes real model calls "
            "and can take over ten minutes if it decides it is due.\n"
            "3. Add QUEUE_ENABLED=true to ~/scaffold-engine/.env, then: docker compose --profile queue up -d queue "
            "(the service queue already exists in ~/scaffold-engine/docker-compose.yml under the queue profile) "
            "and docker compose up -d scaffold-orchestrator.\n"
            "4. Verify: docker logs scaffold-orchestrator --since 2m 2>&1 | grep -c delegated_to_queue prints 2 "
            "(the cleanup loop and the three evaluation jobs both reported delegation), and docker logs "
            "scaffold-queue --since 5m shows the worker starting; within 15 minutes it runs its first chore.\n"
            "Rollback: QUEUE_ENABLED=false, restart the engine, docker compose --profile queue stop queue."
        ),
    ),
    Recipe(
        id="reranker_sidecar",
        steps=(
            ("Start the reranker sidecar container",
             "On the engine host in ~/scaffold-engine: docker compose --profile reranker up -d scaffold-reranker (the first "
             "start loads the model; allow a minute). Done when docker ps shows scaffold-reranker up."),
            ("Point the engine at the sidecar",
             "Add RERANKER_BACKEND=http and RERANKER_URL=http://scaffold-reranker:80 to ~/scaffold-engine/.env, then "
             "docker compose up -d scaffold-orchestrator. Done when (cd ~/scaffold-engine && . scripts/engine_key.sh && "
             "scaffold_curl -s localhost:8000/health) | grep -o "
             "'\"reranker\":{[^}]*}' shows \"status\":\"up\" and a knowledge search still returns results. "
             "Rollback: RERANKER_BACKEND=local, restart the engine, docker compose --profile reranker stop scaffold-reranker."),
        ),
        keywords=("reranker sidecar", "reranker container", "search step to its own container", "reranker_backend"),
        title="Move the slow search step to its own container",
        summary="The relevance re-sort (about 6 s a query, all the CPU it can get) stops stalling everything else.",
        why_off="It is a second container on the same host; the in-process reranker works, just slowly.",
        effort="15 min",
        requires=(),
        detect=_detect_reranker,
        brief=(
            "Run scaffold-engine's reranker as its sidecar container instead of inside the engine process.\n\n"
            + _ENGINE_HOST + "\n\n"
            "Steps on the engine host in ~/scaffold-engine:\n"
            "1. docker compose --profile reranker up -d scaffold-reranker — the service scaffold-reranker already "
            "exists in ~/scaffold-engine/docker-compose.yml under the reranker profile (the engine image with the "
            "same model; the first start loads the model, allow a minute).\n"
            "2. Add RERANKER_BACKEND=http and RERANKER_URL=http://scaffold-reranker:80 to ~/scaffold-engine/.env, "
            "then docker compose up -d scaffold-orchestrator.\n"
            "3. Verify: (cd ~/scaffold-engine && . scripts/engine_key.sh && scaffold_curl -s localhost:8000/health) "
            "| grep -o '\"reranker\":{[^}]*}' shows \"status\":\"up\" (the per-service detail needs the key; "
            "engine_key.sh reads it from .env and keeps it off the command line); "
            "a knowledge search still returns results and the engine stays responsive while one runs.\n"
            "Rollback: RERANKER_BACKEND=local, restart the engine, docker compose --profile reranker stop scaffold-reranker."
        ),
    ),
    Recipe(
        id="step_fsm_strict",
        steps=(
            ("Confirm a week of zero step-rule warnings",
             "On the engine host: docker logs scaffold-orchestrator --since 168h 2>&1 | grep -c step_fsm_violation. Done when "
             "it prints 0. If it does not, STOP and paste the lines (same command without -c): each one is a bug to fix "
             "before going strict, not something to override."),
            ("Switch the rulebook to strict",
             "Add ASSIST_STEP_FSM_STRICT=true to ~/scaffold-engine/.env and restart the engine "
             "(cd ~/scaffold-engine && docker compose up -d scaffold-orchestrator). Done when curl -s localhost:8000/health "
             "reports \"healthy\" and one ordinary assist step (claim → paste → done) still commits normally."),
        ),
        keywords=("step rulebook", "fsm strict", "strict step", "step_fsm_strict"),
        title="Make the step rulebook strict",
        summary="Illegal step-state moves are refused instead of logged and allowed.",
        why_off="Refusing is safer only once the warnings have stayed at zero for a week of real use.",
        effort="5 min, after a week of zero warnings",
        requires=(),
        detect=_detect_fsm_strict,
        brief=(
            "Switch scaffold-engine's assist step state machine to strict mode, but only after confirming it has "
            "logged no violations in a week of normal use.\n\n"
            + _ENGINE_HOST + "\n\n"
            "Steps on the engine host:\n"
            "1. docker logs scaffold-orchestrator --since 168h 2>&1 | grep -c step_fsm_violation — must print 0. "
            "If it is not 0, STOP: show me the lines (same command without -c); each one is a bug to fix before "
            "going strict, not something to override.\n"
            "2. When it is 0: add ASSIST_STEP_FSM_STRICT=true to ~/scaffold-engine/.env and restart the engine.\n"
            "3. Verify: curl -s localhost:8000/health reports \"healthy\", and one ordinary assist step "
            "(claim → paste → done) still commits normally."
        ),
    ),
)

BY_ID: dict[str, Recipe] = {r.id: r for r in RECIPES}


# ---------------------------------------------------------------------------
# Status view + start.
# ---------------------------------------------------------------------------

async def _open_jobs_by_recipe(db) -> dict[str, dict]:
    """{recipe_id: {job_id, status}} for the newest job per recipe, so the
    console can link 'in progress' to the walkthrough and 'off' to the last
    attempt."""
    try:
        async with savepoint(db):  # §17.2452 — a failed read never aborts the caller's session
            rows = (await db.execute(text("""
                SELECT DISTINCT ON (metadata->>'setup_recipe') metadata->>'setup_recipe' AS rid, id::text AS job_id, status
                  FROM jobs WHERE metadata ? 'setup_recipe'
                 ORDER BY metadata->>'setup_recipe', created_at DESC
            """))).mappings().all()
    except Exception as exc:
        logger.warning("engine_setup_jobs_lookup_failed err=%r", exc)
        return {}
    return {r["rid"]: {"job_id": r["job_id"], "status": r["status"]} for r in rows if r["rid"]}


async def list_recipes(db) -> list[dict]:
    jobs = await _open_jobs_by_recipe(db)
    out: list[dict] = []
    for r in RECIPES:
        status, detail = await r.detect(db) if r.detect else ("manual", "")
        job = jobs.get(r.id)
        if status != "on" and job and job["status"] not in _CLOSED_JOB_STATUSES:
            # §17.1192 — the open-walkthrough line REPLACED the detector's, and
            # with it everything the engine had worked out. Live: the card for
            # the write channel named the four prefixes this plan needs while it
            # was `manual`, then dropped them the moment the operator pressed
            # the button — exactly when they were about to be asked for. Keep
            # both: what is happening, and what the engine knows.
            detail = (f"a walkthrough is open (job {job['job_id'][:8]}…, {job['status']})."
                      + (f" {detail}" if detail else ""))
            status = "in_progress"
        out.append({
            "id": r.id, "title": r.title, "summary": r.summary, "why_off": r.why_off, "effort": r.effort,
            "requires": list(r.requires), "status": status, "status_detail": detail,
            "job_id": job["job_id"] if job else None, "job_status": job["status"] if job else None,
        })
    return out


async def known_facts_block(db, recipe: "Recipe", *, owner: Optional[str] = None) -> str:
    """§17.1192 — the answers the engine already holds, appended to a recipe's
    brief before it goes through refinement.

    The write-channel walkthrough opened with nine open questions, two of them
    *"which exact command prefixes does the operator want to allow"* and *"what
    is the exact one-paste install command string and the token value to
    reuse"*. The engine had both: it derives the prefixes from the plan's own
    steps (§17.1189) and it composes that install line itself, token included,
    in every repair hint it prints. Asking the operator to supply what the
    machine is holding is the §17.1180 defect in a new place — and here it is
    worse, because a typed answer can disagree with the registry and strand the
    runner on a token nobody has.

    Deterministic: registry + plan, no model, no outbound call. ``""`` when the
    engine knows nothing worth stating, so an ordinary recipe is unchanged.
    """
    # Only the recipes that act ON the runner get the runner's facts: a token
    # in the brief of an unrelated recipe (the queue worker, the reranker) is
    # noise at best and a credential in the wrong transcript at worst.
    if not (recipe.id == "local_runner" or recipe.id.startswith("runner_")):
        return ""
    lines: list[str] = []
    try:
        ctx = await recipe_context(db, owner=owner)          # §17.2438 — the caller's own session
        if known(ctx, "target_host") or known(ctx, "target_ip"):
            where = ctx.get("target_host") if known(ctx, "target_host") else ctx.get("target_ip")
            lines.append(f"- The target machine is **{where}**"
                         + (f" (reachable at {ctx['target_ip']})" if known(ctx, "target_ip") else "") + ".")
        if ctx.get("token"):
            # §17.2440 — the token's NAME, never its value: this brief goes to the refinement and planning models
            # (cloud providers among them), into jobs.input_text/refined_brief and every trace. The engine fills
            # `<RUNNER_TOKEN>` itself where the operator reads the step (`assist_placeholders`, `recipe_steps`).
            lines.append(f"- A runner token is already registered; write it as `{RUNNER_TOKEN_PLACEHOLDER}` -- the "
                         "engine fills it in where the operator reads the step. REUSE it: never mint a new one "
                         "(that strands the running helper on a token the engine no longer has).")
        if recipe.id in ("runner_writes", "runner_secrets"):
            prefixes = await _plan_write_prefixes(db)
            if prefixes:
                lines.append("- The command prefixes this operator's open plan needs, read off its own steps: "
                             + ", ".join(f"`{p}`" for p in prefixes)
                             + ". Propose exactly these and ask the operator to confirm or trim them; "
                               "do not ask them to produce the list.")
            lines.append(f"- The one-paste install line is: `{fetch_runner(ctx.get('script_url'))} "
                         f"&& python3 /tmp/local_runner_mcp.py --install "
                         f"--port {RUNNER_PORT} --token {RUNNER_TOKEN_PLACEHOLDER} "
                         + ("--write-allow \"<the prefixes above>\"" if recipe.id == "runner_writes"
                            else "--write-allow \"<the prefixes above>\" --secrets-file /etc/scaffold-runner/secrets.env")
                         + "` — one invocation, one --write-allow flag, prefixes quoted and space-separated.")
    except Exception as exc:
        logger.warning("known_facts_block_failed recipe=%s err=%r", recipe.id, exc)
        return ""
    if not lines:
        return ""
    return ("\n\nWHAT THE ENGINE ALREADY KNOWS (do not ask the operator for these — "
            "state them and ask only for a correction):\n" + "\n".join(lines))


async def open_plan_job(db, *, owner: Optional[str] = None) -> Optional[str]:
    """The operator's open BUILD job — the newest unfinished one that actually
    has steps left. §17.2129 — ``owner`` limits it to that owner's jobs (a
    non-admin caller); ``None`` is the engine/admin view over every job.

    Not simply "the newest open job": the moment the operator presses *Walk me
    through it*, the recipe's own walkthrough becomes the newest open job and it
    has no plan at all, so a look-up keyed on recency answers about the wrong
    job and returns nothing. A setup walkthrough is excluded by its own marker,
    and a job with no pending node cannot be the one being asked about.
    """
    row = (await db.execute(text("""
        SELECT j.id FROM jobs j
         WHERE j.status NOT IN ('completed', 'failed', 'cancelled')
           AND COALESCE(j.metadata->>'setup_recipe', '') = ''
           AND EXISTS (SELECT 1 FROM dag_nodes n WHERE n.job_id = j.id AND n.status = 'pending')
           AND (CAST(:owner AS TEXT) IS NULL OR j.owner = CAST(:owner AS TEXT))
         ORDER BY j.updated_at DESC LIMIT 1
    """), {"owner": owner})).first()
    return str(row[0]) if row else None


async def _plan_write_prefixes(db) -> list[str]:
    """The write-allow prefixes the operator's open plan needs (§17.1189)."""
    from app.modules import supervised_runs as _sr
    job_id = await open_plan_job(db)
    if job_id is None:
        return []
    return [p["prefix"] for p in await _sr.write_prefixes_for_job(db, job_id) if p["prefix"]]


async def _wanted_from_open_pause(db, job_id: str) -> list[str]:
    """§17.1195 — prefixes the pause currently on screen was refused for."""
    from app.modules import supervised_runs as _sr
    try:
        async with savepoint(db):  # §17.2452 — a failed read never aborts the caller's session
            row = (await db.execute(text("SELECT metadata->'awaiting_decision' FROM jobs WHERE id = :j"),
                                    {"j": job_id})).scalar()
            frame = row if isinstance(row, dict) else (json.loads(row) if isinstance(row, str) else {})
            return _sr.wanted_prefixes_in(frame or {})
    except Exception as exc:
        logger.warning("wanted_from_open_pause_failed job=%s err=%r", job_id, exc)
        return []


async def prefixes_needed(db) -> list[dict]:
    """§17.1193 — the prefixes with the steps behind each, for the connection
    page (the status line's short form is `_write_prefix_hint`).

    §17.1194 — plus the ones a real step was actually REFUSED for. The list read
    off the plan's words is not the whole truth: what runs is the drafted
    runbook, and it reaches for more (live: ADD65's text named `qm agent` while
    its runbook needed `qm start`). Those arrive marked, so the operator widens
    the list for a reason they can see rather than a guess.
    """
    from app.modules import supervised_runs as _sr
    job_id = await open_plan_job(db)
    if job_id is None:
        return []
    out = await _sr.write_prefixes_for_job(db, job_id)
    have = {p["prefix"] for p in out}
    row = (await db.execute(text("SELECT metadata->'wanted_prefixes' FROM jobs WHERE id = :j"),
                            {"j": job_id})).scalar()
    wanted = list(row if isinstance(row, list) else (json.loads(row) if isinstance(row, str) else []))
    # §17.1195 — and the pause the operator is looking at RIGHT NOW. Reading
    # only what was recorded means a run parked before this existed, or parked
    # by an older build, sends them to copy an install line that is missing the
    # very prefix the card in front of them is refusing. The live frame is the
    # truth for the question "what do I need to allow to get past this?".
    wanted += await _wanted_from_open_pause(db, job_id)
    for p in dict.fromkeys(str(w) for w in wanted or []):
        if p and p not in have:
            out.append({"prefix": p, "steps": [], "why": "a step asked for this and was refused"})
    return out


async def read_prefixes_needed(db) -> list[dict]:
    """§17.1198 — the READ commands this runner needs root for.

    Two sources, and the first is evidence: commands that actually came back
    unable to read (`needs_root_prefixes`, recorded when a supervised run hit
    a privilege wall). The second is the plan's own read-only checks whose head
    is one of the tools that talk to `/etc/pve` — on a Proxmox host `qm status`
    and `pct config` need root exactly as much as `qm set` does, which is the
    thing that is surprising and so worth stating before it bites.
    """
    from app.modules.assist_supervised import read_only, split_segments
    from app.modules.step_classify import step_commands
    from app.modules.supervised_runs import prefix_for
    job_id = await open_plan_job(db)
    if job_id is None:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    row = (await db.execute(text("SELECT metadata->'needs_root_prefixes' FROM jobs WHERE id = :j"),
                            {"j": job_id})).scalar()
    for p in (row if isinstance(row, list) else (json.loads(row) if isinstance(row, str) else [])) or []:
        if str(p) and str(p) not in seen:
            seen.add(str(p))
            out.append({"prefix": str(p), "why": "a step tried this and could not read"})
    rows = (await db.execute(text(
        """SELECT title, description, prompt_template FROM dag_nodes
            WHERE job_id = :j AND status IN ('pending', 'running', 'failed')"""), {"j": job_id})).mappings().all()
    for r in rows:
        for cmd, _s in step_commands("\n".join(str(r.get(k) or "") for k in ("title", "description", "prompt_template"))):
            for seg in split_segments(cmd):
                seg = seg.strip()
                if not seg or not read_only(seg)[0]:
                    continue
                if seg.split()[0] not in _PVE_TOOLS:
                    continue
                p = prefix_for(seg)
                if p and p not in seen:
                    seen.add(p)
                    out.append({"prefix": p, "why": "a check in this plan reads through /etc/pve"})
    return out


#: Tools whose READS go through pmxcfs, so an unprivileged runner cannot use
#: them at all — the surprise §17.1198 was built from.
#:
#: §17.1246 — `pveam` was missing, and it is the one that bit. ADD111 (set up
#: Pi-hole) needed the current Debian template name, which only `pveam available`
#: can give, and the runner's read came back
#:
#:     ipcc_send_rec[1] failed: Unknown error -1
#:     Unable to load access control list: Unknown error -1
#:
#: the exact pmxcfs signature this set exists to predict. Because `pveam` was not
#: listed, no read grant for it was ever offered, so the install line the engine
#: shows the operator could not have fixed the step. The template name the draft
#: used instead was invented (`debian-12-standard_12.7-1_amd64.tar.zst`, which
#: Proxmox answers "no such template"), and `pct create` got as far as building a
#: filesystem before rolling back.
_PVE_TOOLS = frozenset({"qm", "pct", "pveam", "pvesm", "pvesh", "pveum", "pvecm",
                        "pvenode", "ha-manager"})


def install_line(ctx: dict, *, prefixes: Optional[list[str]] = None,
                 sudo_allow: Optional[list[str]] = None,
                 secrets_file: Optional[str] = None) -> str:
    """The one command the operator runs on the target, fully filled in.

    §17.1193 — this string was written out by hand in three recipe steps and in
    `diagnose_runner_path`'s repair text, each with its own idea of the flags.
    One place, so the connection page, the walkthrough and a repair hint cannot
    disagree about what to paste.
    """
    # §17.2439 — every splice is quoted for the operator's ROOT shell. Prefixes come from LLM-drafted runbook commands
    # (`prefix_for`); wrapped in bare double quotes, `tee /etc/$(id)/` ran `id` on paste.
    allow = " ".join(shell_arg(p) for p in (prefixes or []) if p)
    reads = " ".join(shell_arg(p) for p in (sudo_allow or []) if p)
    import shlex as _shlex
    # §17.1204 — the port this runner is REGISTERED on, not the default. The
    # diagnosis above the repair line quotes the registered port ("nothing is
    # listening on port 9001 there"); a line that then says `--port 8790`
    # contradicts the sentence it sits under and reinstalls the helper where
    # the engine is not looking. `diagnose_runner_path`'s checks spell it
    # `port`, `recipe_context` spells it `runner_port`.
    port = ctx.get("port") or ctx.get("runner_port") or RUNNER_PORT
    return (fetch_runner(ctx.get('script_url'))                                # §17.1721 — and refused unless it is ours
            + f" && python3 /tmp/local_runner_mcp.py --install"
            f" --port {_shlex.quote(str(port))}"
            f" --token {_shlex.quote(str(ctx['token'])) if ctx.get('token') else '<the token the engine registered>'}"
            + (f" --write-allow {allow}" if allow else "")
            # §17.1198 — reads that need root are a SEPARATE grant: the write
            # list covers what changes the machine, this covers what the engine
            # cannot even look at without privilege.
            + (f" --sudo-allow {reads}" if reads else "")
            + (f" --secrets-file {_shlex.quote(secrets_file)}" if secrets_file else "")
            # §17.2324 — the runner verifies approvals with the engine's PUBLIC key, so its token mints nothing
            + (f" --approval-pubkey {_shlex.quote(pub)}" if (pub := _approval_pubkey(ctx.get("token"))) else ""))


def _approval_pubkey(token) -> str:
    if not token or str(token).startswith("<"):
        return ""
    try:
        from app.modules.assist_supervised import approval_public_key
        return approval_public_key(str(token))
    except Exception as exc:          # no engine secret / no cryptography: the line still installs (legacy HMAC)
        logger.warning("approval_pubkey_unavailable err=%r", exc)
        return ""


#: characters that are inert inside double quotes in bash (no $ ` " \ ! and no newline)
_PLAIN_ARG_RE = re.compile(r"[A-Za-z0-9 _./:,=+@%^-]+")


def shell_arg(value: str) -> str:
    """§17.2439 — one argument for the operator's shell, never expanded: the readable `"qm set"` when every character
    is inert inside double quotes, else `shlex.quote` (single quotes, `'` escaped)."""
    import shlex as _shlex
    v = str(value)
    return f'"{v}"' if _PLAIN_ARG_RE.fullmatch(v) else _shlex.quote(v)


#: Where the recipe puts the runner's values file. The helper reports its own
#: path from v17; this is the fallback for a runner that answers an older shape.
RUNNER_SECRETS_PATH = "/etc/scaffold-runner/secrets.env"


def repair_install_line(checks: dict) -> tuple[str, str]:
    """§17.1204 — the line that REPAIRS a runner, carrying forward everything
    it already has, plus a phrase saying so.

    `--install` replaces the service outright: the write list, the root-read
    grant and the values file are exactly the flags on the line, and a flag
    that is not on it is revoked. The repair text for `stale_helper` and
    `token` was written by hand as ``--install --port --token`` and nothing
    else, so the one line the engine hands an operator to FIX their runner
    would have closed their write channel — live, a machine trusted with
    `--write-allow ANY` and root, told to refresh to pick up a read fix, would
    have come back read-only and the job would have gone backwards.

    What the runner reports about ITSELF is the authority, and "it holds
    nothing" is one of its answers: a machine deliberately left read-only must
    not be handed a line that opens a write channel. The plan is the fallback
    for the one case where the runner told us nothing at all (a rejected token
    answers nothing) — and then the phrase says the grants are being ADDED,
    because claiming a read-only runner "already allows" them is how an
    escalation gets itself run.
    """
    from app.modules.assist_supervised import ANY as _ANY
    setup = checks.get("runner_setup")
    plan = checks.get("plan_grants") or {}
    answered = isinstance(setup, dict)
    if answered:
        allow = [p for p in (setup.get("allow") or []) if p]
        # v15/v16 report neither field. None means "did not say", so the plan
        # fills in; [] means the runner said it holds none, which stands.
        reads_said = isinstance(setup.get("sudo_allow"), list)
        reads = ([p for p in setup["sudo_allow"] if p] if reads_said
                 else [p for p in (plan.get("sudo_allow") or []) if p])
        secrets_file = setup.get("secrets_file") or (
            RUNNER_SECRETS_PATH if setup.get("secrets") else None)
    else:
        allow = [p for p in (plan.get("allow") or []) if p]
        reads_said = False
        reads = [p for p in (plan.get("sudo_allow") or []) if p]
        secrets_file = None
    if _ANY in allow:
        # §17.1202 — ANY writes `NOPASSWD: ALL`, which already covers reads.
        reads, reads_said = [], True
    line = install_line(checks, prefixes=allow, sudo_allow=reads, secrets_file=secrets_file)
    if not allow and not reads and not secrets_file:
        return line, "the installer replaces the running service"
    kept, added = [], []
    if _ANY in allow:
        kept.append("this machine stays trusted with whatever you approve")
    elif allow:
        (kept if answered else added).append(
            f"the {len(allow)} prefix(es) it already allows stay allowed" if answered
            else f"it gains the {len(allow)} write prefix(es) your plan needs")
    if reads:
        (kept if reads_said else added).append(
            f"the {len(reads)} root-read grant(s) stay" if reads_said
            else f"it gains the {len(reads)} root-read grant(s) your plan needs")
    if secrets_file:
        kept.append("its values file stays wired in")
    return line, " and ".join(kept + added)


async def start_recipe(db, recipe_id: str, *, owner: Optional[str]) -> dict:
    """Open the walkthrough: the recipe's brief goes through the same door as
    any operator idea. Raises KeyError for an unknown id and ValueError when
    a prerequisite recipe is not on."""
    r = BY_ID[recipe_id]
    for dep in r.requires:
        detect = BY_ID[dep].detect
        if detect is None:  # §17.1141 — a prerequisite without a detector cannot be verified
            raise ValueError(f"'{BY_ID[dep].title}' must be on first (no detector to confirm it)")
        st, _ = await detect(db)
        # §17.1180 — `manual` means "the engine CANNOT observe this", not "it is
        # off". `_detect_runner_sudo` returns `manual` by design (the sudoers
        # rule lives on the runner's machine), so this `!= "on"` test made any
        # future recipe that requires `runner_sudo` impossible to start — the
        # dependency could never report `on` no matter what the operator did.
        # An unobservable prerequisite is the operator's call, so it passes with
        # a log line rather than blocking on a check that cannot succeed.
        if st == "manual":
            logger.info(
                "recipe_dep_unverifiable recipe=%s dep=%s — 'manual' detectors "
                "cannot report 'on'; proceeding on the operator's word",
                recipe_id, dep)
        elif st != "on":
            raise ValueError(f"'{BY_ID[dep].title}' must be on first")
    from app.modules.idea_refinement import create_ideation_job
    from app.modules.ideation_workflow import spawn_phase1_background
    brief = r.brief + await known_facts_block(db, r, owner=owner)          # §17.1192, §17.2438
    job_id = await create_ideation_job(brief, db, owner=owner)
    await db.execute(text("""
        UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:m AS jsonb) WHERE id = :jid
    """), {"m": json.dumps({"setup_recipe": r.id, "prescriptive": True}), "jid": job_id})
    await db.commit()
    spawn_phase1_background(job_id, brief)
    logger.info("engine_setup_started recipe=%s job_id=%s", r.id, job_id)
    return {"job_id": job_id, "status": "refining", "recipe": r.id}


async def job_is_prescriptive(db, job_id: str) -> bool:
    """§17.1081b — a PRESCRIPTIVE brief already lists its exact steps: the
    research phase must not branch it into options and the planner must not
    open it with a decision node or an 'inspect/assess' prelude. Live: the
    reranker recipe planned as 'Decide reranker wiring approach' with three
    invented options (one violating its own constraint) and 'Add reranker
    service definition' for a service that already exists. Stamped in
    jobs.metadata by `start_recipe`; any caller may set it."""
    try:
        async with savepoint(db):  # §17.2452 — a failed read never aborts the caller's session
            meta = (await db.execute(text("SELECT metadata FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar()
            if isinstance(meta, str):
                meta = json.loads(meta)
            return bool(isinstance(meta, dict) and meta.get("prescriptive"))
    except Exception as exc:
        logger.warning("prescriptive_lookup_failed job=%s err=%r", job_id, exc)
        return False


PRESCRIBED_BLOCK = """PRESCRIBED PLAN — the operator's brief already lists the exact steps, in order, with the commands to run.
Emit ONE node per listed step, in the brief's order, carrying the brief's own commands and names verbatim.
Do NOT add: decision nodes, "decide/choose/assess/inspect/evaluate options" preludes, alternatives to what
the brief prescribes, or steps that create/download/define things the brief says already exist.
Keep every verification the brief names as its own node. If a listed step is destructive or unclear, keep it
as written and say so in its notes — do not replace it with your own design.

"""


def runner_nudge() -> str:
    """One line for the state check's paste request when no runner is set:
    the moment the operator feels the cost is the moment to say the engine
    can carry it."""
    from app.config import settings
    if (settings.assist_local_runner_server or "").strip():
        return ""
    return ("\n\n_The engine can run these checks itself through a small helper on your machine — "
            "**Capabilities → Let the state check run its own commands** in the console walks you through it._")


# ---------------------------------------------------------------------------
# §17.1144 — the assist knows the engine's own capabilities.
# Live: "please assist me in setting up the local runner on the proxmox server"
# went to the web ("SAX1V1K ES2251 node Proxmox local runner setup verified
# pve-firewall…") and came back as a plan to build a CI-runner VM. The
# recipes existed behind the Capabilities page; nothing in the turn loop
# knew the words. This is the deterministic bridge: a message that names a
# recipe is answered FROM the recipe (what it is, why it is off, its live
# status) and the walkthrough is offered as a staged yes/no — the same scoped
# affirmative the completion offer uses (§17.951).
# ---------------------------------------------------------------------------

SETUP_OFFER_KEY = "pending_setup_offer"


def _paste_shaped(text: str) -> bool:
    """A shell paste that merely contains a keyword is evidence, not a question."""
    t = text or ""
    if len(t) > 700:
        return True
    lines = [ln for ln in t.splitlines() if ln.strip()]
    if len(lines) > 6:
        return True
    return any(ln.lstrip().startswith(("root@", "$ ", "# ", "PS ")) for ln in lines)


def match_recipe(text: str) -> Optional[Recipe]:
    """The recipe an operator message is about, or None. Deterministic, no model."""
    t = " ".join((text or "").lower().split())
    if not t or _paste_shaped(text or ""):
        return None
    for r in RECIPES:
        for k in r.keywords:
            if k in t:
                return r
    return None


RECIPE_STEP_MARK = "Engine capability recipe:"


def recipe_version(recipe: "Recipe") -> str:
    """A short hash of the recipe's step templates: steps stamped with an older
    version are stale (§17.1146 — the first-cut steps carried placeholders)."""
    import hashlib
    return hashlib.sha1("\n".join(f"{t}\n{w}" for t, w in recipe.steps).encode(),
                        usedforsecurity=False).hexdigest()[:8]  # §17.3326 — a staleness stamp stored on steps
LOCAL_RUNNER_MARK = "[scaffold local runner]"   # description tag on the mcp_servers row the assist registers
RUNNER_NAME = "pve-runner"
RUNNER_PORT = 8790
#: §17.2440 — how a brief or a drafted step names the registered runner token; the engine fills the value
RUNNER_TOKEN_PLACEHOLDER = "<RUNNER_TOKEN>"  # noqa: S105 — a placeholder the engine fills, not a credential
# §17.1171 — the unprivileged account scripts/local_runner_mcp.py installs the
# service under. Kept in step with that module's RUNNER_USER by a ci-tier-0 gate.
RUNNER_USER = "scaffold-runner"

# Placeholders shown when a value is not known yet — the guide then asks for
# that ONE thing instead of inventing it.
_UNKNOWN = {
    "target_ip": "<the target machine's IP>", "target_host": "the target machine", "target_user": "<the login user>",
    "engine_url": "http://<the engine host's IP>:8000", "token": "<the token the engine generated>",
    "runner_name": RUNNER_NAME, "runner_port": str(RUNNER_PORT), "runner_user": RUNNER_USER,
    "script_url": "",   # filled by recipe_context: the engine's own route when it is LAN-reachable, else the public repo
    "fetch_runner": "",  # §17.1721 — `fetch_runner(script_url)`, filled beside it
}
# Where the target fetches the helper when the engine is not reachable from it (this
# host binds the API to 127.0.0.1 — the browser's requests arrive as localhost, so the
# engine's own URL is unknown to the target). The repo is public; `main` carries the script.
# §17.1721 — through GitHub's contents API, not raw.githubusercontent.com: live (2026-10-21, after #988 merged helper
# 24), the raw `main` URL kept serving helper 23 from its CDN for over 20 minutes -- a query string did not get past
# it -- and the operator's paste reinstalled the old runner; the API answered the new file at once.
RUNNER_SCRIPT_FALLBACK_URL = ("https://api.github.com/repos/LocketKeyLLC/scaffold-engine/contents/"
                              "scripts/local_runner_mcp.py?ref=main")


def fetch_runner(url: Optional[str] = None) -> str:
    """§17.1721 — the download half of every install line: fetch the helper, then refuse it unless it is the
    version this engine ships. A cached or older copy prints FAILED and installs nothing, instead of quietly
    replacing the service with the runner the operator meant to leave behind."""
    url = url or RUNNER_SCRIPT_FALLBACK_URL
    hdr = " -H 'Accept: application/vnd.github.raw'" if "api.github.com/" in url else ""
    import shlex as _shlex
    line = f"curl -fsSL{hdr} {_shlex.quote(url)} -o /tmp/local_runner_mcp.py"
    alt = _address_twin(url)
    if alt:
        # §17.3167 — the URL is by NAME (scaffold.local), which a host with no mDNS resolver (a stock Proxmox/Debian
        # host) cannot look up: the same file from the engine's address today. The sha256 pin below holds for both.
        # §17.3220 — the address is right here, unlike in a developed step (machine_truth.engine_name_route): it is
        # used once, at paste time, when it is current, and nothing on the host keeps it -- afterwards the engine
        # calls the runner, never the other way round, so there is nothing to re-point when the address moves and no
        # reason to install an mDNS resolver on the Proxmox host as root.
        line = (f"(curl -fsSL {_shlex.quote(url)} -o /tmp/local_runner_mcp.py || curl -fsSL {_shlex.quote(alt)} "
                f"-o /tmp/local_runner_mcp.py)")
    v = expected_helper_version()
    digest = expected_helper_sha256()
    if digest and url != RUNNER_SCRIPT_FALLBACK_URL:
        # §17.2438 — the engine serves ITS OWN file: pinned byte for byte. A version line is not integrity (any file
        # can carry it), and this line runs the download as root with the runner token.
        line += (f" && (echo {_shlex.quote(digest + '  /tmp/local_runner_mcp.py')} | sha256sum -c --quiet - "
                 f"|| (echo 'FAILED: the downloaded runner is not the file this engine ships (sha256 mismatch) -- "
                 f"nothing installed'; false))")
    elif v:   # parentheses, not braces: a rendered step holding `{` reads as an unfilled placeholder
        line += (f" && (grep -q '^HELPER_VERSION = \"{v}\"' /tmp/local_runner_mcp.py || (echo 'FAILED: the "
                 f"downloaded runner is not helper {v} (an older or cached copy) -- nothing installed; paste this "
                 f"line again in a few minutes'; false))")
    return line


def _address_twin(url: str) -> str:
    """``url`` with its ``.local`` host replaced by the engine's address today, when the host is the engine's own
    name and that address is known; else ''."""
    from urllib.parse import urlparse
    from app.modules import lan_presence
    try:
        u = urlparse(url)
        host = (u.hostname or "").lower()
        port = u.port
    except ValueError:
        return ""
    addr = lan_presence.current_address()
    if not host.endswith(".local") or host != lan_presence.lan_name() or not addr:
        return ""
    return u._replace(netloc=f"{addr}:{port}" if port else addr).geturl()


def _url_is_local(url: str) -> bool:
    """An address another machine on the LAN cannot reach this engine at.

    §17.1604 — not only loopback: a single-label name (`scaffold-orchestrator`, the compose service name) resolves only
    on the engine's own Docker network, and an address in one of this container's own subnets is the Docker bridge.
    Live (2026-10-15): a request that came from the pipelines container taught the engine `http://scaffold-orchestrator:8000`;
    the Machines page's install line then told the Proxmox host to `curl` it — "Could not resolve host:
    scaffold-orchestrator" — and the helper-23 update could not be installed."""
    import ipaddress
    from urllib.parse import urlparse
    host = (urlparse(url or "").hostname or "").lower()
    if host in ("", "localhost", "127.0.0.1", "::1", "0.0.0.0"):  # noqa: S104 — an address compared, not a bind
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host                       # a single-label name lives on the Docker network only
    if ip.is_loopback or ip.is_unspecified or ip.is_link_local:
        return True
    return any(ip in net for net in _own_subnets())


def _own_subnets() -> list:
    """The /16s of this container's own IPv4 addresses (the Docker bridges it sits on)."""
    import ipaddress
    import socket
    nets = []
    try:
        for a in socket.gethostbyname_ex(socket.gethostname())[2]:
            ip = ipaddress.ip_address(a)
            if not ip.is_loopback:
                nets.append(ipaddress.ip_network(f"{a}/16", strict=False))
    except (OSError, ValueError) as exc:   # §17.3290 — no resolvable own name: no own subnets to exclude
        from app.utils.best_effort import note_swallowed
        note_swallowed("engine_own_subnets_unresolved", exc, log=logger)
    return nets


def configured_engine_url() -> str:
    """§17.2438 — the engine's LAN URL as CONFIGURED (`SCAFFOLD_LAN_URL`, set by docker-compose.lan.yml), or ''.

    The install line the operator pastes as root on the Proxmox host `curl`s the helper from this URL and hands it
    the runner token, so the URL must come from configuration -- never from a request's Host header, which any
    caller sets (OWASP: do not build URLs from the Host header)."""
    url = os.environ.get("SCAFFOLD_LAN_URL", "").strip().rstrip("/")
    return url if url.startswith(("http://", "https://")) and not _url_is_local(url) else ""


def _trusted_engine_hosts() -> set[str]:
    """§17.2438 — the hosts a LEARNED engine URL may name: the configured LAN URL's host, `SCAFFOLD_LAN_ADDRESS`, and
    the comma-separated `SCAFFOLD_TRUSTED_HOSTS`. Empty: no learned URL is trusted (fail closed)."""
    from urllib.parse import urlparse
    from app.modules import lan_presence
    hosts = {(urlparse(configured_engine_url()).hostname or "").lower(),
             os.environ.get("SCAFFOLD_LAN_ADDRESS", "").strip().lower(),
             # §17.3165 — the name the engine hands out and its address today (from the host's lan.json)
             lan_presence.lan_name() if lan_presence.shared() else "", lan_presence.current_address()}
    hosts |= {h.strip().lower() for h in os.environ.get("SCAFFOLD_TRUSTED_HOSTS", "").split(",")}
    return {h for h in hosts if h}


def trusted_engine_url(url: str) -> str:
    """§17.2438 — `url` (a learned engine URL) when its host is on the allow-list and it is http(s), else ''."""
    from urllib.parse import urlparse
    u = str(url or "").strip().rstrip("/")
    try:
        parsed = urlparse(u)
        host = (parsed.hostname or "").lower()
        _ = parsed.port                                   # a malformed port raises
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or _url_is_local(u) or host not in _trusted_engine_hosts():
        return ""
    if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        return ""
    return u


def engine_url_for(learned: str = "") -> str:
    """§17.2438 — the engine URL an install line may name: the configured one, else a learned one on the allow-list."""
    return configured_engine_url() or trusted_engine_url(learned)


async def remember_engine_url(db, session_id: str, base_url: str) -> None:
    """§17.1146 — the engine learns its own reachable address from the request
    the operator's browser makes: the ONE fact every setup step needs and that
    no fact ledger records. Loopback addresses are not remembered (they are
    not reachable from the target machine). Fail-soft.

    §17.2438 — only a URL whose host is on the trusted list (`trusted_engine_url`): the request's Host header is the
    caller's to set, and this URL becomes what the root install line downloads and runs."""
    url = trusted_engine_url(base_url)
    if not url:
        return
    try:
        await db.execute(text("""
            UPDATE assist_sessions
               SET metadata = jsonb_set(COALESCE(metadata, '{}'::jsonb), '{environment,engine_url}',
                                        to_jsonb(CAST(:u AS text)), true)
             WHERE id = :sid AND COALESCE(metadata->'environment'->>'engine_url', '') <> :u
        """), {"sid": session_id, "u": url})
        await db.commit()
    except Exception as exc:
        logger.warning("engine_url_remember_failed sid=%s err=%r", session_id, exc)


async def _registered_runner_token(db) -> str:
    """§17.1177 — the token the engine has ALREADY registered for the runner,
    so the plan and the registry cannot drift apart. "" when none is registered
    (the first run) or the lookup fails."""
    try:
        from app.modules import assist_local_runner as _lr
        spec = await _lr.runner_spec(db)
    except Exception as exc:
        logger.warning("runner_token_lookup_failed err=%r", exc)
        return ""
    headers = getattr(spec, "headers", None) or {}
    return str(headers.get("X-Runner-Token") or "") if isinstance(headers, dict) else ""


async def recipe_context(db, session_id: Optional[str] = None, *, owner: Optional[str] = None) -> dict:
    """What the engine already knows that a recipe step needs: the target
    machine (system map host + the profile's `user@host`), its own reachable
    URL (remembered from the operator's requests), and a fresh token.

    §17.1192 — ``session_id`` is optional: `start_recipe` runs before any
    session exists, and the newest active walkthrough's ledger holds the same
    facts."""
    import re as _re
    import secrets
    ctx = dict(_UNKNOWN)
    # §17.1177 — REUSE the registered token. This minted a fresh
    # `secrets.token_hex(24)` on EVERY call, and `recipe_steps` bakes it into
    # the step text the operator pastes while `register_local_runner` upserts it
    # into `mcp_servers` — so re-offering the recipe replaced both while steps
    # already in the plan kept the old one. Verified live on this database:
    # ADD74 carried `dbf237d2…` while the registry and ADD76/79/80/93 carried
    # `29aa43f2…`. Running ADD74 produced a 401 that `diagnose_runner_path`
    # reports as "the helper that is running was started with a different
    # --token" — attributing to the operator a mismatch the engine created.
    # A new token is now minted ONLY when none is registered.
    ctx["token"] = await _registered_runner_token(db) or secrets.token_hex(24)
    try:
        # §17.2438 — with no session, the newest active walkthrough OF THE CALLER (`owner`); unscoped only for an
        # owner-less (admin) caller. Before, any owner's newest session supplied the facts the admin's line carries.
        if session_id:
            row = (await db.execute(
                text("SELECT metadata FROM assist_sessions WHERE id = :sid"), {"sid": session_id},
            )).mappings().first()
        elif owner is not None:
            row = (await db.execute(text(
                "SELECT s.metadata FROM assist_sessions s JOIN jobs j ON j.id = s.job_id "
                "WHERE s.status = 'active' AND j.owner = :owner ORDER BY s.updated_at DESC LIMIT 1"),
                {"owner": owner})).mappings().first()
        else:
            row = (await db.execute(
                text("SELECT metadata FROM assist_sessions WHERE status = 'active' "
                     "ORDER BY updated_at DESC LIMIT 1"))).mappings().first()
        meta = (row or {}).get("metadata") or {}
        env = meta.get("environment") if isinstance(meta, dict) else {}
        env = env if isinstance(env, dict) else {}
        host = ((env.get("system_state") or {}).get("host") or {})
        ip = str(((host.get("attrs") or {}).get("ip") or "")).strip()
        if ip:
            ctx["target_ip"] = ip
        m = _re.search(r"\b([a-z_][a-z0-9_-]*)@([a-z0-9][a-z0-9.-]*)", str(env.get("profile") or ""), _re.I)
        if m:
            ctx["target_user"], ctx["target_host"] = m.group(1), m.group(2)
        elif ip:
            ctx["target_host"] = ip
        url = engine_url_for(str(env.get("engine_url") or ""))     # §17.2438 — configured, or learned AND trusted
        if url:
            ctx["engine_url"] = url
    except Exception as exc:
        logger.warning("recipe_context_failed sid=%s err=%r", session_id, exc)
    if not known(ctx, "engine_url") and configured_engine_url():
        ctx["engine_url"] = configured_engine_url()
    ctx["script_url"] = (f"{ctx['engine_url']}/setup/runner/local_runner_mcp.py" if known(ctx, "engine_url")
                         else RUNNER_SCRIPT_FALLBACK_URL)
    ctx["fetch_runner"] = fetch_runner(ctx["script_url"])
    return ctx


def known(ctx: dict, key: str) -> bool:
    return bool(ctx.get(key)) and ctx[key] != _UNKNOWN.get(key)


async def register_local_runner(db, ctx: dict) -> bool:
    """§17.1146 — the engine-side half of the recipe, done BY the engine: the
    mcp_servers row for the runner (name, endpoint, token header) so the operator
    only ever touches the target machine. Idempotent; needs the target IP."""
    if not known(ctx, "target_ip"):
        return False
    from app.modules import runner_tls
    from app.modules.mcp_registry import McpServerSpec, get_server, upsert_server
    # §17.2900 — a runner already pinned at this address stays on https with its pin.
    pin = runner_tls.kept_pin(await get_server(db, ctx["runner_name"]), ctx["target_ip"], int(ctx["runner_port"]))
    spec = McpServerSpec(
        name=ctx["runner_name"], transport="streamable_http",
        endpoint=runner_tls.runner_endpoint(ctx["target_ip"], ctx["runner_port"], pin),
        headers={"X-Runner-Token": ctx["token"]}, enabled=True,
        description=f"{LOCAL_RUNNER_MARK} registered by the assist for {ctx['target_host']}",
        tls_fingerprint=pin,
    )
    spec.validate()
    await upsert_server(db, spec)
    await db.commit()
    try:
        from app.modules import mcp_client
        mcp_client.clear_tool_cache(spec.name)
    except Exception as exc:
        # §17.3290 — the re-registered runner keeps its OLD cached tool list until the cache expires: said.
        from app.utils.best_effort import note_swallowed
        note_swallowed("local_runner_tool_cache_not_cleared", exc, level=logging.WARNING, log=logger, name=spec.name)
    logger.info("local_runner_registered name=%s endpoint=%s", spec.name, spec.endpoint)
    return True


def recipe_steps(recipe: Recipe, *, with_prerequisites: bool = True, ctx: Optional[dict] = None) -> list[dict]:
    """The recipe (and, when asked, its missing prerequisites first) as
    ``[{title, description}]`` ready for ``assist_notes.add_step(steps=…)``.
    Each description ends with a marker line so the plan can be asked whether
    it already carries this recipe."""
    out: list[dict] = []
    values = {**_UNKNOWN, **(ctx or {})}
    if not values.get("script_url"):
        values["script_url"] = (f"{values['engine_url']}/setup/runner/local_runner_mcp.py"
                                if known(values, "engine_url") else RUNNER_SCRIPT_FALLBACK_URL)
    if not values.get("fetch_runner"):
        values["fetch_runner"] = fetch_runner(values["script_url"])
    chain = list(recipe.requires) if with_prerequisites else []
    for rid in chain + [recipe.id]:
        r = BY_ID[rid]
        for i, (title, what) in enumerate(r.steps):
            out.append({"title": title.format_map(values),
                        "description": f"{what.format_map(values)}\n\n_{RECIPE_STEP_MARK} {r.id} v{recipe_version(r)} #{i}_"})
    return out


async def plan_has_recipe(db, session_id: str, recipe_id: str) -> Optional[dict]:
    """The first still-open step of this recipe already in the session's plan
    (``{node_key, title, status}``), or None. Fail-soft."""
    try:
        async with savepoint(db):  # §17.2452 — a failed read never aborts the caller's session
            rows = (await db.execute(text("""
                SELECT d.node_key, d.title, s.status, d.description
                  FROM assist_steps s JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
                 WHERE s.session_id = :sid AND (d.description LIKE :mark_v OR d.description LIKE :mark_old)
                 ORDER BY d.node_key
            """), {"sid": session_id, "mark_v": f"%{RECIPE_STEP_MARK} {recipe_id} v%",
                   "mark_old": f"%{RECIPE_STEP_MARK} {recipe_id}_%"})).mappings().all()
            opened = [dict(r) for r in rows if r["status"] not in ("committed", "skipped", "handed_off")]
            if not opened:
                return None
            # §17.1146 — steps stamped by an OLDER version of the recipe (or by the
            # unversioned first cut) are stale: offer to replace, never guide them.
            want = f"{RECIPE_STEP_MARK} {recipe_id} v{recipe_version(BY_ID[recipe_id])}"
            first = {k: v for k, v in opened[0].items() if k != "description"}
            first["stale"] = any(want not in (r.get("description") or "") for r in opened)
            first["open_keys"] = [r["node_key"] for r in opened]
            return first
    except Exception as exc:
        logger.warning("plan_has_recipe_failed sid=%s recipe=%s err=%r", session_id, recipe_id, exc)
        return None


def capability_answer(recipe: Recipe, *, status: str, detail: str, in_plan: Optional[dict] = None,
                      current_step: Optional[str] = None) -> str:
    """The reply: what the capability is, in the recipe's own plain words, its
    live state on this install, and the offer — to add its steps to THIS plan
    and walk through them here. Every line carries content."""
    head = f"## {recipe.title}\n\n"
    body = (f"That is one of the engine's own optional capabilities, not part of your homelab plan itself. "
            f"{recipe.summary} {recipe.why_off}\n\n")
    n_steps = len(recipe_steps(recipe))
    where = f" right before **{current_step}**" if current_step else ""
    if in_plan and current_step and current_step in (in_plan.get("open_keys") or []):
        where = ""   # §17.1147 — the current step IS one of the stale ones; the new steps take its place
    if in_plan and not in_plan.get("stale"):
        state = (f"**Its steps are already in this plan** — the next open one is **{in_plan['node_key']}: "
                 f"{in_plan['title']}**.\n\n")
        offer = f"Say **guide me on {in_plan['node_key']}** (or press Guide me on that step) and we continue there."
    elif status == "on":
        state = f"**It is already on here:** {detail}\n\n"
        offer = ("Nothing to set up — press **Verify state** on any step and the checks run through it. "
                 "Everything it runs is recorded in this transcript, marked `[local-runner]`.")
    elif in_plan and in_plan.get("stale"):
        keys = ", ".join(in_plan.get("open_keys") or [in_plan["node_key"]])
        state = f"**An older version of its steps is in this plan** ({keys}).\n\n"
        offer = (f"Reply **yes** and I will mark those skipped and add the current {n_steps} steps in their place{where}, "
                 f"filled in with what I already know, and walk you through the first one now.")
    elif status == "blocked":
        pre = ", ".join(BY_ID[x].title for x in recipe.requires) or "its prerequisite"
        state = f"**Not available yet:** {detail}\n\n"
        offer = (f"Reply **yes** and I will add the steps for {pre} first and then for this, {n_steps} steps in all, "
                 f"to this plan{where}, and walk you through the first one now.")
    else:
        state = f"**On this install it is off** — {detail}\n\n"
        offer = (f"Reply **yes** and I will add its {n_steps} steps to this plan{where} (about {recipe.effort}) and walk "
                 f"you through the first one now, the same way as any other step. Reply **no** to leave it off.")
    return head + body + state + offer


async def retire_recipe_steps(db, session_id: str, recipe_id: str) -> list[str]:
    """§17.1146 — mark this recipe's still-open steps skipped (an older version
    is being replaced). Returns the node keys retired."""
    from app.modules.assist_step_fsm import check as _fsm_check  # §17.1074 — the oracle runs before every status write
    rows = (await db.execute(text("""
        SELECT s.node_key, s.job_id, s.status FROM assist_steps s JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
         WHERE s.session_id = :sid AND (d.description LIKE :mark_v OR d.description LIKE :mark_old)
           AND s.status NOT IN ('committed', 'skipped', 'handed_off')
    """), {"sid": session_id, "mark_v": f"%{RECIPE_STEP_MARK} {recipe_id} v%",
           "mark_old": f"%{RECIPE_STEP_MARK} {recipe_id}_%"})).mappings().all()
    keys = [r["node_key"] for r in rows]
    for r in rows:
        _fsm_check("retire_recipe_step", src=r["status"], dst="skipped", node_status="skipped",
                   node_key=r["node_key"], trigger="skip")
        await db.execute(text("UPDATE assist_steps SET status = 'skipped', updated_at = NOW() WHERE session_id = :sid AND node_key = :nk"),
                         {"sid": session_id, "nk": r["node_key"]})
        await db.execute(text("UPDATE dag_nodes SET status = 'skipped', updated_at = NOW(), status_reason = :why "
                              "WHERE job_id = :jid AND node_key = :nk"),
                         {"jid": r["job_id"], "nk": r["node_key"],      # §17.2208
                          "why": f"retired: a newer version of recipe {recipe_id} replaces this step"})
    if keys:
        await db.commit()
        logger.info("recipe_steps_retired sid=%s recipe=%s keys=%s", session_id, recipe_id, keys)
    return keys


async def add_recipe_to_plan(db, session_id: str, recipe: Recipe, *, before_node_key: Optional[str],
                             replace: bool = False) -> dict:
    """Insert the recipe's steps (prerequisites first) into the session's plan
    before the current step, FILLED IN with what the engine already knows
    (target machine, its own URL, a generated token), through the ordinary
    add_step persist path (no model call), and point the session at the first.
    The engine-side half (registering the runner) is done here, by the engine."""
    from app.modules import assist_notes
    ctx = await recipe_context(db, session_id)
    retired: list[str] = []
    if replace:
        retired = await retire_recipe_steps(db, session_id, recipe.id)
        # §17.1147 — live: the anchor was the retired step itself (ADD70 was the
        # current step), and add_step REOPENS its anchor, so the placeholder step
        # came back as pending behind the new ones. Anchor on the step the old
        # ones ran before instead.
        if retired and (not before_node_key or before_node_key in retired):
            before_node_key = await successor_anchor(db, session_id, retired) or None
    registered = False
    if recipe.id in ("local_runner", "runner_sudo"):
        try:
            registered = await register_local_runner(db, ctx)
        except Exception as exc:
            logger.warning("local_runner_register_failed sid=%s err=%r", session_id, exc)
    res = await assist_notes.add_step(
        session_id=session_id, request=recipe.title, before_node_key=before_node_key,
        steps=recipe_steps(recipe, ctx=ctx), db=db,
    )
    res = dict(res or {})
    res["retired"] = retired
    res["registered"] = registered
    res["known"] = {k: known(ctx, k) for k in ("target_ip", "target_user", "engine_url")}
    logger.info("recipe_added_to_plan sid=%s recipe=%s known=%s registered=%s retired=%s",
                session_id, recipe.id, res["known"], registered, retired)
    return res


async def stage_setup_offer(*, session_id: str, recipe_id: str, db, replace: bool = False) -> None:
    from datetime import datetime, timezone
    offer = {"recipe_id": recipe_id, "replace": bool(replace), "staged_at": datetime.now(timezone.utc).isoformat()}
    await db.execute(text("""
        UPDATE assist_sessions
           SET metadata = COALESCE(metadata, '{}'::jsonb) || CAST(:patch AS jsonb), updated_at = NOW()
         WHERE id = :sid
    """), {"sid": session_id, "patch": json.dumps({SETUP_OFFER_KEY: offer})})
    await db.commit()
    logger.info("setup_offer_staged session_id=%s recipe=%s", session_id, recipe_id)


async def get_pending_setup_offer(*, session_id: str, db) -> Optional[dict]:
    try:
        row = (await db.execute(text("SELECT metadata FROM assist_sessions WHERE id = :sid"),
                                {"sid": session_id})).mappings().first()
        meta = (row or {}).get("metadata")
        offer = meta.get(SETUP_OFFER_KEY) if isinstance(meta, dict) else None
        if isinstance(offer, dict) and offer.get("recipe_id") in BY_ID:
            return offer
    except Exception as exc:
        logger.warning("setup_offer_read_failed sid=%s err=%r", session_id, exc)
    return None


async def clear_pending_setup_offer(*, session_id: str, db) -> None:
    try:
        await db.execute(text(
            "UPDATE assist_sessions SET metadata = COALESCE(metadata, '{}'::jsonb) - "  # noqa: S608 — SETUP_OFFER_KEY constant
            f"'{SETUP_OFFER_KEY}', updated_at = NOW() WHERE id = :sid"), {"sid": session_id})
        await db.commit()
    except Exception as exc:
        logger.warning("setup_offer_clear_failed sid=%s err=%r", session_id, exc)


async def successor_anchor(db, session_id: str, retired: list[str]) -> Optional[str]:
    """§17.1147 — the first still-open NON-recipe step that depends on any of
    the retired recipe steps: the step the recipe was inserted before. None
    when nothing depends on them (add_step then anchors on the session's
    pointer, which the caller has already ruled out)."""
    if not retired:
        return None
    try:
        async with savepoint(db):  # §17.2452 — a failed read never aborts the caller's session
            rows = (await db.execute(text("""
                SELECT d.node_key FROM dag_nodes d JOIN assist_steps s ON s.job_id = d.job_id AND s.node_key = d.node_key
                 WHERE s.session_id = :sid AND d.depends_on && CAST(:keys AS text[])
                   AND d.description NOT LIKE :mark AND s.status NOT IN ('committed', 'skipped', 'handed_off')
                 ORDER BY d.execution_order NULLS LAST, d.node_key
            """), {"sid": session_id, "keys": list(retired), "mark": f"%{RECIPE_STEP_MARK}%"})).mappings().all()
    except Exception as exc:
        logger.warning("successor_anchor_failed sid=%s err=%r", session_id, exc)
        return None
    return rows[0]["node_key"] if rows else None


# ---------------------------------------------------------------------------
# §17.1147 — recipe steps are guided BY THE RECIPE, not by the model. Live: the
# guide for the install step spent 42 s, two web searches and five model calls
# to re-derive a step the engine had written itself — and opened with an
# `ls` check of its own invention before the one line the operator had to
# paste. The engine knows exactly what these steps say; it renders them.
# ---------------------------------------------------------------------------

_MARK_RE = None


def recipe_of_node(description: Optional[str]) -> Optional[Recipe]:
    """The recipe a plan step belongs to, from its marker line — only for the
    CURRENT version of its steps (older stamps are stale and get replaced,
    never guided from a template they no longer match)."""
    global _MARK_RE
    import re as _re
    if _MARK_RE is None:
        _MARK_RE = _re.compile(_re.escape(RECIPE_STEP_MARK) + r" ([a-z_]+) v([0-9a-f]{8})(?: #(\d+))?_")
    m = _MARK_RE.search(description or "")
    if not m:
        return None
    r = BY_ID.get(m.group(1))
    if r is None or recipe_version(r) != m.group(2):
        return None
    return r


def _split_step_text(description: str) -> tuple[str, list[str], str, str, str]:
    """``(lead, code_blocks, after, done_when, tail)`` from a step description
    written in the recipe layout: prose, ```fenced``` command blocks, prose
    after them, a sentence that starts with 'Done when', then the marker
    lines (dropped)."""
    import re as _re
    body = description or ""
    body = body.replace(PROBE_MARK, "")
    body = _re.sub(r"_?" + _re.escape(RECIPE_STEP_MARK) + r"[^\n]*", "", body).strip()
    body = _re.sub(r"_?" + _re.escape(REPAIR_MARK) + r"[^\n]*", "", body).strip()
    blocks = _re.findall(r"```(?:bash|sh)?\n(.*?)```", body, _re.S)
    fence_end = max((m.end() for m in _re.finditer(r"```(?:bash|sh)?\n.*?```", body, _re.S)), default=None)
    before = body if fence_end is None else body[:body.find("```")]
    rest = "" if fence_end is None else body[fence_end:]
    if fence_end is None:
        before, rest = "", body
    def _clean(t: str) -> str:
        t = _re.sub(r"```(?:bash|sh)?\n.*?```", "", t, flags=_re.S)
        return _re.sub(r"[ \t]*\n[ \t]*", "\n", t).strip()
    lead, rest = _clean(before), _clean(rest)
    m = _re.search(r"Done when\b", rest)
    after, done = (rest[:m.start()].strip(), rest[m.end():].strip()) if m else (rest, "")
    if fence_end is None and not m:
        lead, after = after, ""
    if fence_end is None and m:
        lead, after = after, ""
    if done:
        done = done[0].upper() + done[1:]
    tail = ""
    m2 = _re.search(r"\bIf (?:it|the check) (?:starts with|fails)[^\n]*", done)
    if m2:
        done, tail = done[:m2.start()].strip(), done[m2.start():].strip()
    return lead, [b.strip() for b in blocks], after, done, tail


async def render_recipe_guide(node_description: Optional[str], *, db) -> Optional[dict]:
    """The walkthrough for a recipe step, rendered from the step itself:
    ``{"text", "meta"}`` or None when the step is not a current recipe step.
    A step carrying PROBE_MARK is checked by the engine right here (the
    recipe's ``probe``), and the result IS the walkthrough."""
    r = recipe_of_node(node_description) or repair_of_node(node_description)
    if r is None:
        return None
    lead, blocks, after, done, tail = _split_step_text(node_description or "")
    meta: dict[str, Any] = {"recipe": r.id, "deterministic": True, "status": "ready"}
    is_repair = repair_of_node(node_description) is not None
    if is_repair:
        meta["repair"] = _repair_class(node_description)
    parts: list[str] = []
    if PROBE_MARK in (node_description or "") and r.probe is not None:
        pr = await _probe_cached(r, db, node_description)
        ok, detail = bool(pr.get("ok")), str(pr.get("detail") or "")
        meta["probe"] = {"ok": ok, "detail": detail, "class": pr.get("class")}
        if ok:
            parts.append(f"## ✅ The engine reached your runner\n\n{detail[0].upper() + detail[1:]}.\n\n"
                         f"{lead}\n\n{done}\n\nNothing to paste — press **✓ Done → next step** (or type `next`).")
        else:
            repair = pr.get("repair") or (tail or "Fix that on the target, then press Guide me on this step to check again.")
            # §17.1148b — the step's own lead ("Nothing to type: …") contradicts a
            # block the operator has to paste; it is not repeated under a ❌.
            parts.append(f"## ❌ The engine could not reach the runner yet\n\n{repair}\n\n"
                         f"(Or press **Guide me** on this step to re-check without pasting.)")
        return {"text": "\n".join(parts), "meta": meta}
    parts.append("## 👉 Do this next\n")
    if lead:
        parts.append(lead + "\n")
    for b in blocks:
        parts.append(f"**Run this now:**\n\n```bash\n{b}\n```\n")
    if after:
        parts.append(after + "\n")
    if done:
        parts.append(f"## ✅ Done when\n\n{done}\n")
    if tail:
        parts.append(tail + "\n")
    if is_repair:
        parts.append("Paste what it printed here — I re-check the connection from the engine host on every paste, "
                     "and mark this done the moment it gets through.")
    else:
        parts.append("Paste what it printed here, or press **✓ Done → next step** (or type `next`) once it says OK.")
    return {"text": "\n".join(parts), "meta": meta}


def recipe_step_index(description: Optional[str]) -> Optional[int]:
    """Which of the recipe's steps this node is (from the ``#n`` in its marker);
    None for markers stamped before §17.1148."""
    recipe_of_node(description)   # compiles _MARK_RE
    m = _MARK_RE.search(description or "") if _MARK_RE else None
    return int(m.group(3)) if m and m.group(3) else None


_INSTALL_MARKERS = ("[1/4]", "[2/4]", "[3/4]", "[4/4]", "OK:", "FAILED:")


def check_install_output(evidence: str) -> Optional[dict]:
    """§17.1148 — the install step's own Done-when, read by the engine: the
    installer prints ONE verdict line. ``None`` when the paste is not the
    installer's output at all (the ordinary verifier judges it)."""
    ev = evidence or ""
    if not any(m in ev for m in _INSTALL_MARKERS):
        return None
    lines = [ln.strip() for ln in ev.splitlines() if ln.strip()]
    ok = [ln for ln in lines if ln.startswith("OK: local runner active")]
    failed = [i for i, ln in enumerate(lines) if ln.startswith("FAILED:")]
    if ok:
        return {"outcome": "success", "reason": ok[-1], "summary": "the installer printed its OK line"}
    if failed:
        i = failed[-1]
        return {"outcome": "failed", "summary": lines[i],
                "reason": "The installer stopped:\n\n```\n" + "\n".join(lines[i:i + 8]) + "\n```\n\n"
                          "Paste is recorded — let's fix that and re-run the same install line."}
    return {"outcome": "incomplete", "summary": "the installer's verdict line is missing",
            "reason": ("The install is not finished, or the paste stopped early: the installer ends with ONE line "
                       "starting with `OK:` or `FAILED:` and that line is not here. Let it finish (the dependency "
                       "step can take a minute), then paste from `[1/4]` through the last line.")}


async def verify_recipe_submit(*, db, session_id: str, node_key: str, evidence: str) -> Optional[dict]:
    """§17.1148 — a recipe step is verified BY THE RECIPE, before (instead of)
    the model verifier: the verify step re-runs the engine's probe; the install
    step reads the installer's verdict line. Returns the verdict dict the
    submit endpoint already understands (``outcome`` success | incomplete |
    failed, ``reason``, ``summary``) plus ``recipe``; None when the step is not
    a current recipe step or the recipe has nothing to say."""
    try:
        async with savepoint(db):  # §17.2452 — a failed read never aborts the caller's session
            desc = (await db.execute(text("""
                SELECT d.description FROM assist_steps s JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
                 WHERE s.session_id = :sid AND s.node_key = :nk
            """), {"sid": session_id, "nk": node_key})).scalar()
    except Exception as exc:
        logger.warning("verify_recipe_submit_lookup_failed sid=%s nk=%s err=%r", session_id, node_key, exc)
        return None
    r = recipe_of_node(desc)
    if r is None:
        from app.modules import assist_guest_reach as _gr
        if _gr.guest_step_class(desc):      # §17.1154 — a guest-check step: re-run the reachability probes
            return await _gr.verify_guest_step(db=db, session_id=session_id, node_key=node_key,
                                               description=desc or "", evidence=evidence)
        rr = repair_of_node(desc)
        if rr is None or rr.probe is None:
            return None
        # §17.1149 — a REPAIR step: the engine re-checks the path on every paste.
        # Reached → the repair is done (and the verify step behind it will pass).
        # A DIFFERENT failure now → a fresh diagnosis (incomplete). The SAME
        # failure → None: the ordinary verifier reads what the operator pasted.
        pr = await rr.probe(db)
        cls = _repair_class(desc)
        if pr.get("ok"):
            v = {"outcome": "success", "reason": pr.get("detail") or "the engine reaches the runner now",
                 "summary": "the engine reaches the runner now", "recipe": rr.id, "probe_class": "ok"}
        elif pr.get("class") != cls:
            v = {"outcome": "incomplete", "summary": pr.get("detail") or "still not reachable", "recipe": rr.id,
                 "probe_class": pr.get("class"),
                 "reason": (f"**Progress — the failure changed:** {pr.get('detail') or ''}\n\n" + (pr.get("repair") or ""))}
        else:
            # §17.1149 — the SAME failure after the repair: the step is not done
            # (its Done-when is "the engine reaches the runner"), so no commit —
            # but the engine's own knowledge is exhausted here, and the turn
            # loop continues into the fix flow so the model reads the paste for
            # the next thing to check. Live drive: deferring to the ordinary
            # verifier COMMITTED the step on a paste that proved nothing.
            v = {"outcome": "incomplete", "summary": pr.get("detail") or "still not reachable", "recipe": rr.id,
                 "probe_class": pr.get("class"), "exhausted": True,
                 "reason": (f"**Still not reachable from the engine host after that** — {pr.get('detail') or ''}\n\n"
                            f"So this step is not done yet. I read what you pasted for the next thing to check:")}
            logger.info("recipe_repair_same_class sid=%s nk=%s class=%s — not done; the fix flow reads the paste",
                        session_id, node_key, cls)
            return v
        logger.info("recipe_submit_verified sid=%s nk=%s recipe=%s outcome=%s class=%s repair=%s",
                    session_id, node_key, rr.id, v["outcome"], pr.get("class"), cls)
        return v
    if PROBE_MARK in (desc or "") and r.probe is not None:
        forget_probe(r.id)
        pr = await r.probe(db)
        if pr.get("ok"):
            v = {"outcome": "success", "reason": pr.get("detail") or "the engine reached the runner",
                 "summary": "the engine reached the runner"}
        else:
            v = {"outcome": "incomplete", "summary": pr.get("detail") or "the engine could not reach the runner",
                 "reason": (f"**The engine still cannot reach the runner** — {pr.get('detail') or ''}\n\n"
                            + (pr.get("repair") or ""))}
        v.update({"recipe": r.id, "probe_class": pr.get("class")})
        logger.info("recipe_submit_verified sid=%s nk=%s recipe=%s outcome=%s class=%s",
                    session_id, node_key, r.id, v["outcome"], pr.get("class"))
        return v
    if r.id == "local_runner" and recipe_step_index(desc) in (0, None) and "--install" in (desc or ""):
        v = check_install_output(evidence)
        if v is None:
            return None
        v["recipe"] = r.id
        logger.info("recipe_submit_verified sid=%s nk=%s recipe=%s outcome=%s", session_id, node_key, r.id, v["outcome"])
        return v
    return None


# ---------------------------------------------------------------------------
# §17.1149 — a runner repair is a PLAN STEP. Live: the ❌ card carried the
# diagnosis and the firewall block, and the operator pressed Guide me and read
# "the same error". A repair the engine can name is walked like every other
# step: inserted before the verify step, guided (deterministically), pasted,
# verified by re-probing, then the verify step passes on its own.
# ---------------------------------------------------------------------------

REPAIR_MARK = "Engine capability repair:"
_PROBE_CACHE: dict[str, tuple[float, dict]] = {}
PROBE_CACHE_S = 45.0


async def _probe_cached(r: Recipe, db, node_description: Optional[str]) -> dict:
    """One probe per guide: prepare_recipe_step probes, the render that follows
    reuses it (a ✅/❌ is never older than PROBE_CACHE_S)."""
    import time as _t
    key = f"{r.id}:{id(r.probe)}"
    hit = _PROBE_CACHE.get(key)
    if hit and hit[0] > _t.monotonic():
        return hit[1]
    if r.probe is None:
        return {"ok": False, "class": "unknown", "detail": "this recipe has no probe", "repair": ""}
    pr = await r.probe(db)
    _PROBE_CACHE[key] = (_t.monotonic() + PROBE_CACHE_S, pr)
    return pr


def forget_probe(recipe_id: str) -> None:
    for k in [k for k in _PROBE_CACHE if k.startswith(f"{recipe_id}:")]:
        _PROBE_CACHE.pop(k, None)


def repair_of_node(description: Optional[str]) -> Optional[Recipe]:
    import re as _re
    m = _re.search(_re.escape(REPAIR_MARK) + r" ([a-z_]+) ([a-z_]+)_", description or "")
    return BY_ID.get(m.group(1)) if m else None


def _repair_class(description: Optional[str]) -> Optional[str]:
    import re as _re
    m = _re.search(_re.escape(REPAIR_MARK) + r" ([a-z_]+) ([a-z_]+)_", description or "")
    return m.group(2) if m else None


_REPAIR_TITLES = {
    "port_filtered": "Open port {port} on {host}'s firewall for the engine",
    "port_closed": "Start the local runner service on {host}",
    "host_down": "Confirm {host}'s address and that the runner is up",
    "token": "Re-run the runner install so its token matches the engine's",
    "stale_helper": "Refresh the local runner helper on {host} (one paste)",
    "not_runner": "Free port {port} on {host} for the local runner",
    "unknown": "Get the local runner on {host} answering the engine",
}


def repair_step(recipe: Recipe, pr: dict) -> Optional[dict]:
    """``{title, description}`` for the repair the probe named, in the recipe
    layout (lead, one fenced block, Done when) + the repair marker. None when
    the probe found nothing to repair (ok / unregistered)."""
    cls = pr.get("class") or "unknown"
    if cls in ("ok", "unregistered"):
        return None
    ch = pr.get("checks") or {}
    host, port = ch.get("host") or "the target", ch.get("port") or RUNNER_PORT
    repair = pr.get("repair") or ""
    import re as _re
    m = _re.search(r"```bash\n(.*?)```", repair, _re.S)
    block = m.group(1).strip() if m else ""
    lead = repair.split("```")[0].strip() if "```" in repair else repair.strip()
    lead = lead.replace("**What I checked from the engine host:**", "What the engine checked from its own host:")
    after = repair.split("```", 2)[2].strip() if repair.count("```") >= 2 else ""
    after = _re.sub(r"Paste what it printed here and I re-check the connection right away\.?", "", after).strip()
    done = {
        "port_filtered": f"Done when the paste shows the ACCEPT rule for port {port} and pve-firewall status says enabled/running — I re-check the connection from the engine on every paste.",
        "port_closed": "Done when systemctl status shows active (running) and ss shows python listening on the port — I re-check the connection from the engine on every paste.",
        "host_down": f"Done when the paste shows the address and an active service; if the address is not {host}, tell me the right one — I re-check the connection from the engine on every paste.",
        "token": "Done when the installer's last line starts with OK: — I re-check the connection from the engine on every paste.",
        "stale_helper": "Done when the installer's last line starts with OK: — I re-check the helper's version from the engine on every paste.",
        "not_runner": f"Done when nothing else holds port {port} and the runner service is active — I re-check the connection from the engine on every paste.",
        "unknown": "Done when the paste shows the service active and listening — I re-check the connection from the engine on every paste.",
    }[cls]
    desc = lead + ("\n```bash\n" + block + "\n```\n" if block else "\n") + (after + "\n" if after else "") + done
    title = _REPAIR_TITLES.get(cls, _REPAIR_TITLES["unknown"]).format(host=host, port=port)
    return {"title": title, "description": f"{desc}\n\n_{REPAIR_MARK} {recipe.id} {cls}_"}


async def open_repair_step(db, session_id: str, recipe_id: str) -> Optional[str]:
    """The node_key of this recipe's still-open repair step in the session, or None."""
    try:
        async with savepoint(db):  # §17.2452 — a failed read never aborts the caller's session
            row = (await db.execute(text("""
                SELECT d.node_key FROM assist_steps s JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
                 WHERE s.session_id = :sid AND d.description LIKE :mark
                   AND s.status NOT IN ('committed', 'skipped', 'handed_off')
                 ORDER BY d.node_key LIMIT 1
            """), {"sid": session_id, "mark": f"%{REPAIR_MARK} {recipe_id} %"})).mappings().first()
            return row["node_key"] if row else None
    except Exception as exc:
        logger.warning("open_repair_step_lookup_failed sid=%s err=%r", session_id, exc)
        return None


async def prepare_recipe_step(db, session_id: str, node_key: str) -> Optional[dict]:
    """§17.1149 — run BEFORE a step is guided. For a recipe VERIFY step whose
    probe fails with a repair the engine can name: insert the repair step
    before it (or find the one already open), present it, and return
    ``{"node_key", "title", "note", "existing", "class"}`` so the caller guides
    THAT step. None when there is nothing to divert to."""
    try:
        async with savepoint(db):  # §17.2452 — a failed read never aborts the caller's session
            desc = (await db.execute(text("""
                SELECT d.description FROM assist_steps s JOIN dag_nodes d ON d.job_id = s.job_id AND d.node_key = s.node_key
                 WHERE s.session_id = :sid AND s.node_key = :nk
            """), {"sid": session_id, "nk": node_key})).scalar()
    except Exception as exc:
        logger.warning("prepare_recipe_step_lookup_failed sid=%s nk=%s err=%r", session_id, node_key, exc)
        return None
    r = recipe_of_node(desc)
    if r is None or r.probe is None or PROBE_MARK not in (desc or ""):
        return None
    forget_probe(r.id)                      # a Guide press is a fresh check
    pr = await _probe_cached(r, db, desc)
    if pr.get("ok"):
        return None
    step = repair_step(r, pr)
    if step is None:
        return None
    existing = await open_repair_step(db, session_id, r.id)
    if existing:
        try:
            await _present(db, session_id, existing)
        except Exception as exc:
            logger.warning("repair_step_present_failed sid=%s nk=%s err=%r", session_id, existing, exc)
        logger.info("recipe_repair_step_existing sid=%s verify=%s repair=%s class=%s", session_id, node_key, existing, pr.get("class"))
        return {"node_key": existing, "title": step["title"], "existing": True, "class": pr.get("class"),
                "note": (f"🔧 I checked the runner again: {pr.get('detail')}\n\nThe repair step **{existing}: {step['title']}** "
                         f"is still open — here it is:")}
    from app.modules import assist_notes
    res = await assist_notes.add_step(session_id=session_id, request=step["title"], before_node_key=node_key,
                                      steps=[step], db=db)
    new_key = (res or {}).get("node_key")
    if not new_key:
        return None
    try:
        await _present(db, session_id, new_key)
    except Exception as exc:
        logger.warning("repair_step_present_failed sid=%s nk=%s err=%r", session_id, new_key, exc)
    logger.info("recipe_repair_step_added sid=%s verify=%s repair=%s class=%s", session_id, node_key, new_key, pr.get("class"))
    return {"node_key": new_key, "title": step["title"], "existing": False, "class": pr.get("class"),
            "note": (f"🔧 I checked the runner from the engine host: {pr.get('detail')}\n\n"
                     f"That is something to fix on the target, so I added it to the plan as **{new_key}: {step['title']}**, "
                     f"right before this step. We come back here when it is done — here is the repair step:")}


async def _present(db, session_id: str, node_key: str) -> None:
    """Claim a pending step for the operator (pending → presented on the
    step, pointer on it) — the same shape assist_next produces."""
    from app.modules.assist_step_fsm import check as _fsm_check
    st = (await db.execute(text("SELECT status FROM assist_steps WHERE session_id = :sid AND node_key = :nk"),
                           {"sid": session_id, "nk": node_key})).scalar()
    if st == "pending":
        _fsm_check("repair_step_present", src="pending", dst="presented", node_status=None, node_key=node_key, trigger="claim")
        await db.execute(text("UPDATE assist_steps SET status = 'presented', presented_at = NOW(), updated_at = NOW() "
                              "WHERE session_id = :sid AND node_key = :nk AND status = 'pending'"),
                         {"sid": session_id, "nk": node_key})
    await db.execute(text("UPDATE assist_sessions SET current_node_key = :nk, updated_at = NOW() WHERE id = :sid"),
                     {"sid": session_id, "nk": node_key})
    await db.commit()


async def ensure_helper_refresh_step(db, session_id: str, node_key: Optional[str]) -> Optional[dict]:
    """§17.1151 — when the helper on the target is older than the engine's
    gate, the refresh is a plan step (like any repair): inserted before the
    current step, presented, guided. Returns ``{node_key, title, note, existing}``
    or None when the helper is current (or nothing is registered)."""
    r = BY_ID["local_runner"]
    forget_probe(r.id)
    pr = await _probe_cached(r, db, PROBE_MARK)
    if pr.get("class") != "stale_helper":
        return None
    step = repair_step(r, pr)
    if step is None:
        return None
    existing = await open_repair_step(db, session_id, r.id)
    if existing:
        await _present(db, session_id, existing)
        return {"node_key": existing, "title": step["title"], "existing": True, "class": "stale_helper",
                "note": f"🔧 {pr.get('detail')}\n\nThe refresh step **{existing}: {step['title']}** is still open — here it is:"}
    if not node_key:
        row = (await db.execute(text("SELECT current_node_key FROM assist_sessions WHERE id = :sid"), {"sid": session_id})).scalar()
        node_key = row
    from app.modules import assist_notes
    res = await assist_notes.add_step(session_id=session_id, request=step["title"], before_node_key=node_key,
                                      steps=[step], db=db)
    new_key = (res or {}).get("node_key")
    if not new_key:
        return None
    await _present(db, session_id, new_key)
    logger.info("helper_refresh_step_added sid=%s before=%s repair=%s", session_id, node_key, new_key)
    return {"node_key": new_key, "title": step["title"], "existing": False, "class": "stale_helper",
            "note": (f"🔧 {pr.get('detail')}\n\nI added **{new_key}: {step['title']}** right before your current step — one "
                     f"paste, then we continue where we were:")}


async def repoint_after_repair(db, session_id: str, node_key: str) -> Optional[str]:
    """§17.1152 — after a recipe/repair step commits, the operator goes BACK to
    the step it was inserted before (the open non-recipe step that depends on
    it), not to the earliest claimable step in the plan. Live: ADD79's commit
    sent the session to ADD17 (an NVIDIA step) instead of ADD49. The anchor
    may itself be a recipe step (a repair sits before the VERIFY step); only
    another repair is never the target (§17.1153 — the end-to-end test caught
    the recipe exclusion)."""
    try:
        async with savepoint(db):  # §17.2452 — a failed read never aborts the caller's session
            row = (await db.execute(text("""
                SELECT d.node_key FROM dag_nodes d JOIN assist_steps s ON s.job_id = d.job_id AND s.node_key = d.node_key
                 WHERE s.session_id = :sid AND :nk = ANY(d.depends_on)
                   AND d.description NOT LIKE :m2 AND d.description NOT LIKE :m3
                   AND s.status IN ('pending', 'presented')
                 ORDER BY d.execution_order NULLS LAST, d.node_key LIMIT 1
            """), {"sid": session_id, "nk": node_key, "m2": f"%{REPAIR_MARK}%", "m3": "%Engine guest check:%"})).mappings().first()
    except Exception as exc:
        logger.warning("repoint_after_repair_lookup_failed sid=%s nk=%s err=%r", session_id, node_key, exc)
        return None
    if not row:
        return None
    try:
        await _present(db, session_id, row["node_key"])
    except Exception as exc:
        logger.warning("repoint_after_repair_present_failed sid=%s nk=%s err=%r", session_id, row["node_key"], exc)
        return None
    logger.info("repoint_after_repair sid=%s from=%s to=%s", session_id, node_key, row["node_key"])
    return row["node_key"]
