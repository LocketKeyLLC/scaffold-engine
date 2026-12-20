"""§17.1409 — rehearse a settings-editing draft against copies of the real files.

Live, 2026-10-06/07. ADD122 ("implement the Palworld settings capability") went through
a dozen drafts. Each passed every shape gate the engine had, and each would have
broken the game server's settings or done nothing: a comma split that mangled
`CrossplayPlatforms=(Steam,Xbox,PS5,Mac)`, a save that dropped the
`[/Script/Pal.PalGameWorldSettings]` header, a PUT that ignored its body, a restart of
a unit that does not exist. Reading a draft cannot keep up with that; running it can.
The operator chose it: "coder model + round-trip test". (The coder model was measured
and is not better: 0/3 round trips either way. The rehearsal is the lever.)

The rehearsal service (`docker/rehearsal`, an internal network, chroot per job) runs
the draft's own commands and files against COPIES of the files they touch -- read off
the machines here, through the read-only channel -- with `ssh`/`sudo`/`systemctl`/
`pct`/`qm` standing in locally. Then it does what a user of the feature would do:
read the settings through the draft's GET, send them straight back through its PUT,
and compare the file with what it said before. A draft whose save does not reproduce
the file is refused with the evidence, and the redraft is told exactly what broke.

Fail-soft in the one direction that is safe: a rehearsal that cannot run (the
service is down, a file cannot be read) refuses nothing; it is logged as a gap.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shlex
from typing import Optional

logger = logging.getLogger("scaffold.rehearsal")

REHEARSAL_URL = os.environ.get("REHEARSAL_URL", "http://scaffold-rehearsal:8799")
#: the marker `_SHAPE_REFUSALS` keys on, so a failed rehearsal drives a redraft
MARK = "the rehearsal ran this block against copies of the real files"

#: a route the step's own text names: `http://127.0.0.1:3001/api/palworld/settings`
_ROUTE_RE = re.compile(r"https?://127\.0\.0\.1:(\d{2,5})(/[A-Za-z0-9_./-]+)")
#: files of a service's own directory worth copying: code and config, not dependencies or backups
_SKIP_RE = re.compile(r"/node_modules/|/\.git/|\.bak(?:\.|$)|\.log$|/package-lock\.json$")
MAX_SEED_FILES = 40
MAX_SEED_BYTES = 256_000


def roundtrip_target(node: Optional[dict], services: Optional[list]) -> Optional[dict]:
    """The round trip this step promises, or None: a route the step's text names, and a
    measured service config the step is about (its service named in the step)."""
    text = " ".join(str((node or {}).get(k) or "") for k in ("title", "description"))
    m = _ROUTE_RE.search(text)
    if not m:
        return None
    # §17.1414 — the step's OWN check decides the test. A settings round trip needs a resource the
    # step READS back (a GET). ADD123's check is a POST that asks Radarr for a film: it was rehearsed
    # as a GET/PUT round trip on Radarr's config, 404'd eight rounds running on a GET that never
    # existed, and could not have passed. A step whose check of its route is a write is not this test.
    route_checks = [c for c in re.findall(r"`([^`]*" + re.escape(m.group(0)) + r"[^`]*)`", text)]
    if route_checks and all(re.search(r"\s-X\s*(?:POST|PUT|PATCH|DELETE)\b|\s(?:-d|--data(?:-\w+)?)\s", c)
                            for c in route_checks):
        return None
    # §17.1419 — and only a step that SAVES: a round trip is "GET, then PUT it back". Live, ADD124 (a
    # read-only proxy to the engine's /health) was handed this test because its text names a route and a
    # measured service; to "pass" it the model invented `PUT /api/scaffold-engine` forwarding a PUT to
    # /health. A step whose text names no PUT and no save is tested by its own request instead.
    if not re.search(r"\bPUT\b|\bsav(?:e|es|ing)\b|\bwrites?\b", text):      # ADD122 said "read/write"
        return None
    url = f"http://127.0.0.1:{m.group(1)}{m.group(2).rstrip('.')}"
    low = text.lower()
    for svc in services or []:
        name = str(getattr(svc, "name", "") or "")
        configs = [str(c) for c in (getattr(svc, "configs", None) or [])]
        if not name or not configs or name.lower() not in low:
            continue
        live = configs[0]
        baseline = str(getattr(svc, "empty_beside", "") or "") or next(
            (c for c in configs[1:] if "default" in c.rsplit("/", 1)[-1].lower()), "")
        return {"get": url, "put": url, "config": live, "baseline": baseline,
                "config_guest": str(getattr(svc, "guest", "")), "config_vm": bool(getattr(svc, "vm", False)),
                "port": m.group(1)}
    return None


#: `cat`'s own complaint, which the read channel returns as output (live: a seed `/opt/`
#: whose "content" was `cat: /opt/: Is a directory`, and the job crashed writing it)
_CAT_ERROR_RE = re.compile(r"^cat: .*(?:Is a directory|No such file or directory|Permission denied)\s*$")


def listing_command(in_guest: str, wd: str) -> str:
    """§17.1417 — a service directory's own files. `node_modules` is pruned IN the find: live, CT 111's
    listing was 317 lines of it and the read channel cut it off at `/opt/` before `scaffold-kit/` --
    the files the step works on can be the ones that never arrive. (`-prune` with parentheses is
    refused by the read-only channel; `-not -path` is not -- both measured.)"""
    # §17.1496 — a measured path is a VALUE, quoted as a shell word (`shlex.quote` leaves a plain
    # path untouched); a workdir with a space became `find /opt/my app` and two "No such file"s.
    return (f'{in_guest} find {shlex.quote(wd)} -maxdepth 3 -type f -size -256k '
            f'-not -path "*/node_modules/*" -not -path "*/.git/*"')


async def _cat(spec, gid: str, vm: bool, path: str) -> Optional[str]:
    from app.modules import service_truth as st
    if not path or path.endswith("/"):
        return None
    ok, out = await st._probe(spec, f"{st.in_guest(gid, vm)} cat {shlex.quote(path)}")
    if not ok or _CAT_ERROR_RE.match(str(out or "").strip()):
        return None
    if len(out or "") >= RUNNER_OUTPUT_CAP - 64:
        return await _cat_in_chunks(spec, gid, vm, path)       # §17.1600 — the runner cut it
    return out


#: §17.1600 — the runner returns at most this many characters of a command's output (local_runner_mcp.py's
#: `[:20000]`), silently. Live (c2792d4b): CT 111's served index.html is 48,897 bytes and every develop read of
#: it came back as its first 20,000 characters -- the page the model was asked to change, cut, with no sign.
RUNNER_OUTPUT_CAP = 20000
#: base64 characters per chunk: a multiple of 4 (each chunk decodes on its own), well under the cap
_B64_CHUNK = 16000


async def _cat_in_chunks(spec, gid: str, vm: bool, path: str) -> Optional[str]:
    """A file larger than the runner's output cap, read as base64 slices and checked against its size. None when
    any slice fails or the bytes do not add up -- a cut file is never returned as if it were whole."""
    import base64
    from app.modules import service_truth as st
    g, q = st.in_guest(gid, vm), shlex.quote(path)
    ok, size_out = await st._probe(spec, f"{g} stat -c %s {q}")
    try:
        size = int(str(size_out or "").strip().split()[-1]) if ok else -1
    except (ValueError, IndexError):
        size = -1
    if size < 0 or size > MAX_SEED_BYTES:
        return None
    total = (size + 2) // 3 * 4
    parts: list[str] = []
    for start in range(1, total + 1, _B64_CHUNK):
        end = min(start + _B64_CHUNK - 1, total)
        # §17.2117 — the WHOLE inner script is quoted for the outer shell: `sh -c "… '{path}' …"` left `$` and
        # backticks in the path to the outer shell's double quotes
        script = shlex.quote(f"base64 -w0 {q} | cut -c {start}-{end}")
        ok, chunk = await st._probe(spec, f"{g} sh -c {script}")
        chunk = "".join(str(chunk or "").split())
        if not ok or len(chunk) != end - start + 1:
            logger.warning("chunked_read_failed path=%s at=%d got=%d", path, start, len(chunk))
            return None
        parts.append(chunk)
    try:
        raw = base64.b64decode("".join(parts), validate=True)
    except Exception:
        return None
    if len(raw) != size:
        return None
    return raw.decode("utf-8", errors="replace")


async def seeds_for(spec, target: dict, services: Optional[list]) -> list[dict]:
    """Copies of every file the rehearsal needs, read through the read-only channel:
    the config and its baseline, and the code + unit of the service that serves the route."""
    from app.modules import service_truth as st
    seeds: list[dict] = []
    for path in (target.get("config"), target.get("baseline")):
        if path:
            body = await _cat(spec, target["config_guest"], target["config_vm"], path)
            if body is not None:
                seeds.append({"path": path, "content": body})
    host = next((s for s in services or [] if target.get("port") in tuple(getattr(s, "ports", ()) or ())), None)
    if host is not None and getattr(host, "workdir", ""):
        gid, vm, wd = str(host.guest), bool(getattr(host, "vm", False)), str(host.workdir)
        ok, listing = await st._probe(spec, listing_command(st.in_guest(gid, vm), wd))
        paths = [p.strip() for p in (listing or "").split("\n")
                 if p.strip().startswith(wd.rstrip("/") + "/") and not p.strip().endswith("/")] if ok else []
        for p in [p for p in paths if not _SKIP_RE.search(p)][:MAX_SEED_FILES]:
            body = await _cat(spec, gid, vm, p)
            if body is not None and len(body) <= MAX_SEED_BYTES:
                seeds.append({"path": p, "content": body})
        if getattr(host, "unit", ""):
            unit_path = f"/etc/systemd/system/{host.unit}"
            body = await _cat(spec, gid, vm, unit_path)
            if body is not None:
                seeds.append({"path": unit_path, "content": body})
    return seeds


_LOOPBACK_URL_RE = re.compile(r"""['"]?(https?://(?:127\.0\.0\.1|localhost)(?::\d+)?/[^\s'"]*)""")
_METHOD_RE = re.compile(r"(?:^|\s)(?:-X|--request)\s*['\"]?([A-Z]+)")
_DATA_RE = re.compile(r"""(?:^|\s)(?:-d|--data(?:-raw|-binary)?)\s+(?:'([^']*)'|"((?:[^"\\]|\\.)*)")""")


def acceptance_requests(checks: list[str]) -> list[dict]:
    """§17.1417 — the step's own write checks (`curl -X POST -d '…' http://127.0.0.1:3001/…`) as requests
    the sandbox can send to the service it started. Only loopback: a call to another machine is not
    this service's route, and the sandbox reaches no machine."""
    out: list[dict] = []
    for c in checks or []:
        m = _LOOPBACK_URL_RE.search(c)
        if not m or not re.search(r"\bcurl\b", c):
            continue
        d = _DATA_RE.search(c)
        body = (d.group(1) if d and d.group(1) is not None else (d.group(2) if d else None))
        meth = _METHOD_RE.search(c)
        out.append({"method": meth.group(1) if meth else ("POST" if body is not None else "GET"),
                    "url": m.group(1), "body": body})
    return out


#: §17.1417 — the stand-in key in the sandbox: obviously not a key, and never sent anywhere real (the
#: sandbox reaches no machine)
STAND_IN_KEY = "rehearsal-stand-in-not-a-key"


def stand_in_keys(services: Optional[list]) -> list[dict]:
    """Seeds standing in for the config files a delivery reads keys from (`pct exec 103 -- cat
    /var/lib/radarr/config.xml`): in the sandbox `pct` runs here, where that file does not exist, so
    without a stand-in every version stops at "could not read RADARR_API_KEY" and nothing is tested."""
    from app.modules import machine_values as mv
    out: list[dict] = []
    for svc in services or []:
        r = mv._SERVICES.get(str(getattr(svc, "name", "") or "").lower())
        if r is None or r.command or not r.paths:
            continue
        out.append({"path": r.paths[0],
                    "content": f"<Config>\n  <ApiKey>{STAND_IN_KEY}</ApiKey>\n  <Port>1</Port>\n</Config>\n"})
    return out


async def rehearse(commands: list[str], files: list[dict], target: Optional[dict], seeds: list[dict],
                   url: Optional[str] = None, known_units: Optional[list[str]] = None,
                   users: Optional[list[dict]] = None, accept: Optional[list[dict]] = None) -> Optional[dict]:
    """POST the job to the rehearsal service; the report, or None when it cannot run."""
    job = {"seeds": seeds, "files": [{"path": f.get("path"), "content": f.get("content")} for f in files or []],
           "commands": list(commands or []), "known_units": list(known_units or []),
           "users": list(users or []),
           "roundtrip": {k: target[k] for k in ("get", "put", "config", "baseline")} if target else None,
           "accept": list(accept or [])}
    try:
        import httpx
        async with httpx.AsyncClient(timeout=300) as client:
            r = await client.post(f"{url or REHEARSAL_URL}/rehearse", json=job)
            r.raise_for_status()
            return r.json()
    except Exception as exc:
        logger.warning("rehearsal_unavailable err=%r", exc)
        return None


def _scrubbed(v):
    """§17.2117 — every string of the sandbox report masked (BEFORE it is sliced: a key cut in half no longer
    matches its shape)."""
    from app.modules.supervised_runs import scrub_run_output
    if isinstance(v, str):
        return scrub_run_output(v, None)
    if isinstance(v, dict):
        return {k: _scrubbed(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return type(v)(_scrubbed(x) for x in v)
    return v


def refusal_from(report: Optional[dict]) -> list[dict]:
    """`[{command, why}]` when the rehearsal shows the draft does not do its job; else [].

    §17.2117 — the refusal is the next redraft's prompt (a model, possibly a cloud one) and the record: the
    GET/PUT bodies, `file_after`, the diffs and the server log it quotes are what a settings route serves --
    API keys and passwords among them -- so the report is scrubbed first, and the refusal again."""
    refused = _refusal_from(_scrubbed(report) if report else report)
    from app.modules.supervised_runs import scrub_run_output
    return [{**r, "why": scrub_run_output(str(r.get("why") or ""), None)} for r in refused]


def _refusal_from(report: Optional[dict]) -> list[dict]:
    if not report or report.get("error"):
        if report and report.get("error"):
            logger.warning("rehearsal_could_not_run err=%s stderr=%r", report.get("error"),
                           str(report.get("stderr") or "")[-400:])
        return []
    if report.get("roundtrip") is None and report.get("accept") is not None:
        return _acceptance_refusal(report)
    rt = report.get("roundtrip") or {}
    if rt.get("ok"):
        return []
    bits: list[str] = []
    failed = [c for c in report.get("commands") or [] if c.get("exit")]
    if failed:
        c = failed[0]
        bits.append(f"`{c.get('command', '')[:90]}` exited {c.get('exit')}: "
                    f"{' '.join(str(c.get('out') or '').split())[-220:]}")
    if rt.get("get_status") != 200:
        bits.append(f"GET {rt.get('get_status')}: {' '.join(str(rt.get('get_body') or '').split())[:160]}")
    else:
        if rt.get("put_status") != 200:
            bits.append(f"PUT of the settings GET returned answered {rt.get('put_status')}: "
                        f"{' '.join(str(rt.get('put_body') or '').split())[:160]}")
            if report.get("parses_json_body") is False:
                bits.append("NO file of the backend parses a JSON body -- there is no `app.use(express.json())` "
                            "(or bodyParser) anywhere, so `req.body` is undefined in every PUT. The route must "
                            "turn it on (`app.use(express.json())` before the routes, or `express.json()` as the "
                            "PUT route's own middleware)")
        if rt.get("header_kept") is False:
            bits.append("the file lost its `[section]` header")
        if rt.get("expected_keys") is not None:
            bits.append(f"{rt.get('expected_keys')} settings before, {rt.get('got_keys')} after")
        if rt.get("missing"):
            bits.append(f"missing after the save: {', '.join(rt['missing'][:5])}")
        if rt.get("changed"):
            bits.append("changed by a save that should change nothing: "
                        + ", ".join(f"{k}={a!r}->{b!r}" for k, a, b in rt["changed"][:3]))
        if rt.get("extra"):
            bits.append(f"keys that were never there: {', '.join(map(str, rt['extra'][:4]))}")
        if rt.get("file_after") is not None:
            bits.append(f"the file after the save begins `{' '.join(str(rt['file_after']).split())[:160]}`")
    # §17.1413b — on any failed round trip with a GET, show what went in and what came back:
    # live, six rounds could not see that the PUT was sent `{"settings": {...}}` because this line
    # only appeared when the PUT itself failed
    if rt.get("get_status") == 200:
        bits.append(f"what the test sent: GET answered `{' '.join(str(rt.get('get_body') or '').split())[:160]}` "
                    f"and the PUT carried exactly that, as `Content-Type: application/json`; the PUT answered "
                    f"{rt.get('put_status')} `{' '.join(str(rt.get('put_body') or '').split())[:120]}`")
    # §17.1411b — and WHY, whatever the status: what the block did to the backend's own
    # files. Live: five repairs kept a `sed` that matched no line in server.js; GET answered
    # 404 (or the EARLIER run's leftover route answered), and nothing said the draft's own
    # edit had changed nothing.
    unchanged = [p for p in report.get("unchanged_files") or [] if p.endswith((".js", ".py", ".ts"))]
    changed = report.get("changed_files") or []
    if unchanged and not any(str(c.get("path", "")).endswith((".js", ".py", ".ts")) for c in changed):
        bits.append(f"after the block, {', '.join(f'`{p}`' for p in unchanged[:3])} "
                    f"{'is' if len(unchanged) == 1 else 'are'} EXACTLY as before -- this draft's edit changed "
                    f"nothing (an edit that matches no line inserts nothing and still exits 0), so whatever "
                    f"answered was not this draft's route")
    for c in changed[:2]:
        bits.append(f"`{c.get('path')}` changed: {' '.join(str(c.get('diff') or '').split())[:300]}")
    if report.get("server_log") and "listening" not in str(report.get("server_log")).lower()[-200:]:
        bits.append(f"the backend said: {' '.join(str(report['server_log']).split())[-240:]}")
    return [{"command": "(rehearsal)", "why": (
        f"{MARK} (read off the machines just now) and did what a user of the feature would: read the settings "
        f"through its GET and sent them straight back through its PUT -- a save that changes nothing. "
        f"The file must still say the same thing. It did not: " + "; ".join(bits or ["the round trip failed"])
        + ". Parse the settings with their nesting in mind (a value can itself be `(A,B,C)`), keep the "
          "section header, write what the PUT body asks for, and restart the unit the facts name.")}]


def _acceptance_refusal(report: dict) -> list[dict]:
    """§17.1417 — the sandbox ran the delivery, started the service, and sent the step's own request."""
    bad = [a for a in report.get("accept") or [] if not a.get("ok")]
    bits: list[str] = []
    # the step's own request also runs in the block, and in here it always fails (`curl -f` on the error
    # about the unreachable API): that is not the version's fault, and the answer below says what it got
    urls = [str(a.get("url") or "") for a in report.get("accept") or []]
    failed = [c for c in report.get("commands") or [] if c.get("exit")
              and not any(u and u.split("://", 1)[-1].split("/", 1)[-1] in str(c.get("command") or "") for u in urls)]
    if not bad and not failed:
        return []
    if not bad:
        # §17.1496 — the delivery itself exited non-zero and the sandbox then started the OLD code,
        # whose existing routes answered: that answered for nothing. A developed step whose
        # `deliver.sh` dies (live: the runner-held credential no sandbox has) was passed as
        # "rehearsed" without the version ever running.
        c = failed[0]
        return [{"command": "(rehearsal)", "why": (
            f"{MARK} (read off the machines just now) and ran the delivery, which did not finish: "
            f"`{c.get('command', '')[:90]}` exited {c.get('exit')}: "
            f"{' '.join(str(c.get('out') or '').split())[-220:]}. The service that answered the step's "
            f"request was the code already there, not this version.")}]
    if failed:
        c = failed[0]
        bits.append(f"`{c.get('command', '')[:90]}` exited {c.get('exit')}: "
                    f"{' '.join(str(c.get('out') or '').split())[-220:]}")
    for a in bad[:2]:
        st, body = a.get("status"), " ".join(str(a.get("body") or "").split())[:200]
        if st == 404:
            bits.append(f"{a.get('method')} {a.get('url')} answered 404 `{body}` -- nothing serves that route: "
                        f"the service's entry file never loads the module that defines it")
        elif not st:
            bits.append(f"{a.get('method')} {a.get('url')} got no answer at all ({body}) -- the service is not "
                        f"running: it did not start, or crashed on load")
        else:
            bits.append(f"{a.get('method')} {a.get('url')} answered {st} `{body}`")
    if report.get("server_log"):
        bits.append(f"the service said: {' '.join(str(report['server_log']).split())[-300:]}")
    return [{"command": "(rehearsal)", "why": (
        f"{MARK} (read off the machines just now), started the service with this version's files, and sent "
        f"it the step's own request. Another machine's API cannot be reached from the sandbox, so an error "
        f"ABOUT that call is expected -- but the route must exist and the service must run. It did not: "
        + "; ".join(bits) + ".")}]


# ── §17.1411: repair from the best attempt, and remember it ─────────────────────

#: extra drafts a rehearsal-only refusal gets, each shown the best draft so far
REPAIRS = int(os.environ.get("REHEARSAL_REPAIRS", "5"))
_BEST_KEY = "rehearsal_best"


def score(report: Optional[dict]) -> int:
    """How far a rehearsal report is from a passing round trip: 0 is a pass, lower is closer.

    Live, 2026-10-07: three reask rounds of ADD122 went 122->122-but-no-header, then a
    missing directory, then a Python crash -- each round started from nothing, so the
    near-miss was thrown away. Refusal COUNTS cannot rank these (each is one refusal);
    the evidence can.
    """
    if not report or report.get("error"):
        return 10_000
    if report.get("roundtrip") is None and report.get("accept") is not None:     # §17.1417
        bad = [a for a in report["accept"] if not a.get("ok")]
        urls = [str(a.get("url") or "").split("://", 1)[-1].split("/", 1)[-1] for a in report["accept"]]
        fails = sum(1 for c in report.get("commands") or [] if c.get("exit")
                    and not any(u and u in str(c.get("command") or "") for u in urls))
        # §17.1496 — a delivery that exited non-zero is never a pass, whatever the old code answered
        return (1000 * fails) if not bad else 1000 * fails + sum(5000 if not a.get("status") else 3000 for a in bad)
    rt = report.get("roundtrip") or {}
    if rt.get("ok"):
        return 0
    s = 0
    s += 1000 * sum(1 for c in report.get("commands") or [] if c.get("exit"))
    if rt.get("get_status") != 200:
        return s + 5000
    if rt.get("put_status") != 200:
        s += 2000
    if rt.get("header_kept") is False:
        s += 50
    exp, got = rt.get("expected_keys") or 0, rt.get("got_keys") or 0
    s += abs(int(exp) - int(got)) * 10
    s += 5 * (len(rt.get("missing") or []) + len(rt.get("changed") or []) + len(rt.get("extra") or []))
    return max(s, 1)


def repair_note(previous_runbook: str, previous_why: str) -> str:
    """The retry note for a repair draft: the best draft so far, verbatim, and what failed."""
    body = str(previous_runbook or "")
    if len(body) > 14_000:
        body = body[:14_000] + "\n… (truncated)"
    return (
        "REHEARSAL REPAIR (§17.1411). Your closest draft so far is below, VERBATIM, followed by what the "
        "rehearsal showed when it ran that exact draft against copies of the real files. Start FROM that draft: "
        "keep everything the evidence does not point at -- those parts worked -- and change only what it "
        "names. Do not rewrite it from scratch.\n\n=== YOUR CLOSEST DRAFT ===\n" + body
        + "\n=== WHAT THE REHEARSAL SHOWED ===\n" + " ".join(str(previous_why or "").split())[:2400])


async def _all_best(db, job_id: str) -> dict:
    from sqlalchemy import text
    raw = (await db.execute(text("SELECT metadata FROM jobs WHERE id = :jid"), {"jid": job_id})).scalar()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    best = (raw or {}).get(_BEST_KEY) if isinstance(raw, dict) else None
    return dict(best) if isinstance(best, dict) else {}


async def best_so_far(db, job_id: str, node_key: str) -> Optional[dict]:
    """The best rehearsed attempt a previous pause kept for this step, or None."""
    entry = (await _all_best(db, job_id)).get(node_key)
    return entry if isinstance(entry, dict) and entry.get("runbook") else None


async def remember_best(db, job_id: str, node_key: str, entry: Optional[dict]) -> None:
    """Keep (or, with None, forget) the best rehearsed attempt for this step on the job.

    One whole-key patch (`|| CAST(:patch AS jsonb)`), never a bound parameter as a
    jsonb key or array element -- asyncpg cannot type those (see the memory note)."""
    from sqlalchemy import text
    # §17.2448 — ONE statement that touches only this step's key. It read the whole map, changed one key and wrote the
    # whole map back, so two steps of one job finishing rounds together (parallel execution) dropped each other's
    # best attempt. The UPDATE re-reads the row it locks, so concurrent writers compose.
    sub = "COALESCE(metadata->'" + _BEST_KEY + "', '{}'::jsonb)"
    if entry is None:
        expr, params = f"{sub} - CAST(:nk AS text)", {"nk": node_key}
    else:
        expr, params = f"{sub} || CAST(:patch AS jsonb)", {"patch": json.dumps({node_key: entry})}
    await db.execute(text("UPDATE jobs SET metadata = COALESCE(metadata, '{}'::jsonb) || "  # noqa: S608 — _BEST_KEY constant, values bound
                          f"jsonb_build_object('{_BEST_KEY}', {expr}) WHERE id = :jid"), {**params, "jid": job_id})
    await db.commit()
