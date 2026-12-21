"""§17.1346 — the engine measures the SERVICES on a guest, not just the guest.

`machine_truth` measures machines: running or not, disks, MAC, address, agent,
units. Nothing measured the APPLICATIONS on them — which guest an app lives in,
which port it answers on, where its config is, which user it runs as, whether it
rewrites that config itself. So every draft re-derived all of it from the step's
prose, and every rule that reads prose became a new way to be wrong. One day's
worth, all the same shape:

* a step about an ssh key was drafted as a 4.6 GB game install, because the guest
  is NAMED after the game (§17.1339);
* the shared-storage step was drafted inside Jellyfin, the one container that
  already had the mount, because its measured note mentioned Jellyfin first
  (§17.1340);
* `in-container 999:996` — a service's uid and gid — read as guest 999, and a
  correct host command was refused for not reaching it (§17.1344);
* an edit to qBittorrent's config was thrown away because the service rewrites
  that file on shutdown, which nothing knew (§17.1343);
* the root-folder step put Sonarr's call inside Radarr's container, where there is
  no sonarr config and nothing listening on 8989.

Every one of those is a fact a machine will state plainly when asked. This module
asks:

    systemctl show -p Id -p User -p Group -p ExecStart -p FragmentPath <unit>
    ss -tlnp                      → the port, with the process holding it
    id <user>                     → uid, gid
    stat -c '%U:%G %a %n' <conf>  → who owns the config, and who may write it

and hands the answers to the drafter as facts and to the gates as values to
compare against, in place of prose.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Optional

from app.modules.remote_cmd import Raw, glob, safe_name, safe_path

logger = logging.getLogger("scaffold")

#: `ExecStart={ path=/opt/Radarr/Radarr ; argv[]=/opt/Radarr/Radarr -nobrowser -data=/var/lib/radarr ; … }`
_ARGV_RE = re.compile(r"argv\[\]=(?P<argv>[^;]*)")
#: `LISTEN 0 512 *:7878 *:* users:(("Radarr",pid=127,fd=319))`
_LISTEN_RE = re.compile(r"^LISTEN\s+\S+\s+\S+\s+(?P<local>\S+)\s+\S+\s*(?:users:\((?P<users>.*)\))?\s*$", re.M)
_PROC_RE = re.compile(r'\("(?P<proc>[^"]+)",pid=(?P<pid>\d+)')
#: `uid=999(radarr) gid=996(radarr) groups=…`
_ID_RE = re.compile(r"uid=(?P<uid>\d+)\((?P<user>[^)]*)\)\s+gid=(?P<gid>\d+)\((?P<group>[^)]*)\)")
#: `radarr:radarr 644 /var/lib/radarr/config.xml`
_STAT_RE = re.compile(r"^(?P<owner>[^:\s]+):(?P<group>[^\s]+)\s+(?P<mode>\d{3,4})\s+(?P<path>\S.*)$", re.M)
#: where an app is told to keep its data: `-data=/var/lib/radarr`, `--config /etc/x`
_DATA_RE = re.compile(r"(?:^|\s)(?:-{1,2}(?:data|config|configdir|conf|config-file)[= ])(?P<path>/[^\s]+)")


@dataclass
class ServiceTruth:
    """What a machine says about one service it runs. Every field is a read; a
    field that could not be read is empty, never a guess."""
    guest: str = ""
    unit: str = ""
    name: str = ""
    state: str = ""
    user: str = ""
    group: str = ""
    uid: str = ""
    gid: str = ""
    argv: str = ""
    fragment: str = ""
    data_dir: str = ""
    #: §17.1346b — every config file the service has, because one app keeps several
    #: (`qBittorrent.conf` beside `qBittorrent-data.conf`, Jellyfin's four XMLs) and
    #: a gate that knows only the first misses the file the step actually edits.
    configs: tuple[str, ...] = ()
    config_stat: dict = field(default_factory=dict)   # path -> (owner:group, mode)
    address: str = ""                                # §17.1368 — the guest's own IPv4
    vm: bool = False                                 # §17.1402 — a VM is reached through its agent
    workdir: str = ""                                # §17.1402 — the unit's WorkingDirectory
    empty_beside: str = ""                           # §17.1404 — live config empty; the template it should hold
    empty_bytes: int = 0                             # §17.1405c — how empty: 1 byte is a lone newline
    ports: tuple[str, ...] = ()
    reads: dict = field(default_factory=dict)

    @property
    def config(self) -> str:
        return self.configs[0] if self.configs else ""

    @property
    def config_owner(self) -> str:
        return (self.config_stat.get(self.config) or ("", ""))[0]

    @property
    def config_mode(self) -> str:
        return (self.config_stat.get(self.config) or ("", ""))[1]

    def rewrites(self, path: str) -> Optional[bool]:
        """Can this service write `path`? None when unmeasured."""
        owner, mode = self.config_stat.get(str(path or ""), ("", ""))
        if not owner or not self.user:
            return None
        try:
            bits = int(mode or "0", 8)
        except ValueError:
            return None
        who, _, grp = owner.partition(":")
        if who == self.user:
            return bool(bits & 0o200)
        if grp and grp == self.group:
            return bool(bits & 0o020)
        return False

    @property
    def rewrites_its_own_config(self) -> Optional[bool]:
        """Can this service write the file that configures it?

        §17.1343 — qBittorrent's conf is `qbittorrent-nox:qbittorrent-nox 664`, so
        the service owns it and rewrites the whole file when it shuts down: an edit
        made while it runs is replaced. Caddy's Caddyfile is root-owned and caddy
        runs as `caddy`, so editing it live is safe. None when unmeasured.
        """
        hits = [self.rewrites(p) for p in self.configs]
        return True if any(h is True for h in hits) else (False if any(h is False for h in hits) else None)

    def says(self) -> str:
        """One line for the drafter: the facts, not prose."""
        bits = [f"{self.name} on guest {self.guest}"
                + (f" (at {self.address})" if self.address else "")]
        if self.ports:
            bits.append("port " + "/".join(self.ports))
        if self.user:
            bits.append(f"runs as {self.user}" + (f" (uid {self.uid}, gid {self.gid})" if self.uid else ""))
        if self.unit:
            bits.append(f"unit {self.unit}" + (f" ({self.state})" if self.state else ""))
        if self.workdir:
            bits.append(f"installed in {self.workdir}")          # §17.1402
        if self.config and _is_template(self.config):
            # §17.1403 — said plainly, so a drafter never edits the template and calls it done
            bits.append(f"settings TEMPLATE {self.config} (the server copies from it and does not read it; "
                        f"the live settings file was not found)")
        elif self.config:
            own = self.rewrites_its_own_config
            bits.append(f"config {self.config}" + (" (the service rewrites it: stop it before editing)"
                                                   if own else " (not writable by the service)" if own is False else ""))
            if self.empty_beside:
                bits.append(f"{self.config.rsplit('/', 1)[-1]} is EMPTY ({self.empty_bytes} byte"
                            + ("" if self.empty_bytes == 1 else "s")
                            + (", a lone newline -- `[ -s FILE ]` is TRUE for it, so test for the setting line, "
                               "not the size" if self.empty_bytes == 1 else "")
                            + f"), so the server runs on the defaults in {self.empty_beside}: there is no setting "
                              f"line to edit until that template's contents are copied into it")
        return " · ".join(bits)


def parse_show(text: str) -> dict:
    """`systemctl show -p …` into a dict, with `ExecStart`'s argv pulled out."""
    out: dict = {}
    for ln in str(text or "").split("\n"):
        if "=" not in ln:
            continue
        k, _, v = ln.partition("=")
        out[k.strip()] = v.strip()
    m = _ARGV_RE.search(out.get("ExecStart", ""))
    if m:
        out["argv"] = " ".join(m.group("argv").split())
    return out


def parse_id(text: str) -> tuple[str, str, str, str]:
    """``(user, uid, group, gid)`` out of `id <user>`."""
    m = _ID_RE.search(str(text or ""))
    return (m.group("user"), m.group("uid"), m.group("group"), m.group("gid")) if m else ("", "", "", "")


def parse_stat(text: str) -> tuple[str, str, str]:
    """``(owner:group, mode, path)`` out of `stat -c '%U:%G %a %n'`."""
    m = _STAT_RE.search(str(text or ""))
    return (f"{m.group('owner')}:{m.group('group')}", m.group("mode"), m.group("path")) if m else ("", "", "")


def parse_stats(text: str) -> list[tuple[str, str, str]]:
    """``[(owner:group, mode, path)]`` for every line of a multi-file `stat`."""
    out: list[tuple[str, str, str]] = []
    for m in _STAT_RE.finditer(str(text or "")):
        out.append((f"{m.group('owner')}:{m.group('group')}", m.group("mode"), m.group("path").strip()))
    return out


def ports_of(ss_text: str, proc: str) -> tuple[str, ...]:
    """The ports a process is LISTENing on, from `ss -tlnp`.

    The process name is the binary's, not the unit's (`Radarr` for
    `radarr.service`), so the match is case-insensitive, and one name may extend
    the other (`qbittorrent` / `qbittorrent-nox`). §17.2173 — the WHOLE shorter
    name must be the other's prefix: a 4-character prefix gave `jellyfin` and
    `jellyseerr` each other's ports.
    """
    want = re.sub(r"[^a-z0-9]", "", str(proc or "").lower())
    if not want:
        return ()
    out: list[str] = []
    for m in _LISTEN_RE.finditer(str(ss_text or "")):
        users = m.group("users") or ""
        names = [re.sub(r"[^a-z0-9]", "", p.group("proc").lower()) for p in _PROC_RE.finditer(users)]
        if not any(n == want or (min(len(n), len(want)) >= 4 and (n.startswith(want) or want.startswith(n)))
                   for n in names if n):
            continue
        port = str(m.group("local")).rsplit(":", 1)[-1]
        if port.isdigit() and port not in out:
            out.append(port)
    return tuple(out)


def ports_of_pids(ss_text: str, pids) -> tuple[str, ...]:
    """§17.2173 — the ports the given processes LISTEN on: a unit's ports by the pids that belong to it, which no
    process name can confuse (two `node` services, `jellyfin` beside `jellyseerr`)."""
    want = {str(p) for p in pids or ()}
    out: list[str] = []
    if not want:
        return ()
    for m in _LISTEN_RE.finditer(str(ss_text or "")):
        if not any(p.group("pid") in want for p in _PROC_RE.finditer(m.group("users") or "")):
            continue
        port = str(m.group("local")).rsplit(":", 1)[-1]
        if port.isdigit() and port not in out:
            out.append(port)
    return tuple(out)


def data_dir_of(argv: str) -> str:
    """Where the service was told to keep its data (`-data=/var/lib/radarr`)."""
    m = _DATA_RE.search(" " + str(argv or ""))
    return m.group("path").rstrip("/") if m else ""


def _is_template(path: str) -> bool:
    """`DefaultPalWorldSettings.ini`, `default.conf.example`: a file to copy from, not the live one."""
    base = str(path or "").rsplit("/", 1)[-1].lower()
    return base.startswith("default") or base.endswith((".example", ".sample", ".dist", ".template"))


def _globs(cands: list[str]) -> list:
    """§17.2354 — each candidate as shell text: a plain path quoted, a glob kept only when its literal head is a
    plain path (``remote_cmd.glob``); anything else dropped."""
    out: list = []
    for c in cands:
        if "*" not in c:
            if safe_path(c):
                out.append(c)
            continue
        head, _, tail = c.partition("*")
        base, _, last = head.rpartition("/")
        if safe_path(base):
            try:
                out.append(glob(base, "/" + last + "*" + tail))
            except ValueError:
                continue
    return out


def config_candidates(name: str, user: str, data_dir: str, home: str = "", workdir: str = "") -> list[str]:
    """Paths worth a `stat`, most specific first. No invention: each is either the
    service's own data dir, or its home, or a name the unit itself gave."""
    out: list[str] = []
    if data_dir:
        out += [f"{data_dir}/config.xml", f"{data_dir}/{name}.conf", f"{data_dir}/settings.json"]
    # §17.1402 — the unit's own WorkingDirectory is a name the unit gave: Palworld's
    # `palworld.service` says `/opt/palworld`, where `DefaultPalWorldSettings.ini` is.
    if workdir:
        out += [f"{workdir}/config.xml", f"{workdir}/*.ini", f"{workdir}/*.conf",
                # §17.1403 — an Unreal server reads its settings from `<Game>/Saved/Config/<Platform>/`:
                # Palworld's live file is `/opt/palworld/Pal/Saved/Config/LinuxServer/PalWorldSettings.ini`
                f"{workdir}/*/Saved/Config/*/*.ini"]
    base = (home or f"/var/lib/{name}").rstrip("/")
    # §17.1346b — the directory under `.config` is the APP's own spelling, not the
    # unit's: qBittorrent keeps its file at `.config/qBittorrent/qBittorrent.conf`
    # while the service is `qbittorrent-nox`. The shell's glob finds it; guessing
    # the capitalisation does not.
    out += [f"{base}/config.xml", f"{base}/.config/*/*.conf", f"{base}/*.conf", f"/etc/{name}/*.xml"]
    return list(dict.fromkeys(out))


def measured_units_by_guest(services: list) -> dict:
    """``{guest: [unit names]}`` for every service the engine MEASURED.

    §17.1357 — `unsourced_service_name` was handed `_truth.units`: the unit list
    of the step's SUBJECT guest alone. ADD132's draft said
    `pct exec 105 -- systemctl is-active qbittorrent-nox.service` — correct,
    measured that evening, `LoadState=loaded` — and was refused with
    "`qbittorrent-nox` is not a unit anything the engine holds names", because
    103's list does not have it.

    By GUEST, not pooled: a union would also stop refusing `pct exec 103 --
    systemctl restart qbittorrent-nox`, the right unit in the wrong container,
    and measurement says nothing else catches that (`values_from_another_guest`
    judges ports, data dirs and configs, not units).
    """
    out: dict = {}
    for svc in services or []:
        gid = str(getattr(svc, "guest", "") or "")
        if not gid:
            continue
        names = out.setdefault(gid, [])
        for n in (getattr(svc, "name", ""), re.sub(r"\.service$", "", str(getattr(svc, "unit", "")))):
            if n and n not in names:
                names.append(n)
    return out


def table(services: list[ServiceTruth], reading=None) -> str:
    """The facts block handed to every draft about this step's machines.

    §17.1363 — followed by the SCOPE of those facts. The header asserts "read
    just now; use these values, do not infer others" and used to say nothing
    about what had NOT been read, so a draft could not tell a measured blank
    from an unmeasured one — which is how §17.1356/1357/1360/1361 happened.
    """
    lines = [s.says() for s in services if s.name]
    head = ("SERVICES MEASURED ON THESE MACHINES (read just now; use these values, do not infer others):\n"
            + "\n".join(f"- {ln}" for ln in lines)) if lines else ""
    scope = reading.says() if reading is not None else ""
    return "\n\n".join([t for t in (head, scope) if t])


def in_guest(gid: str, vm: bool = False) -> str:
    """§17.1402 — the prefix that runs a command INSIDE guest `gid`.

    Every read here was `pct exec`, which reaches containers only. Live,
    2026-10-06, ADD122 (a control-panel backend that edits the Palworld server's
    settings) was drafted against `/home/aedefruscio/Steam/…/PalServer` and an ssh
    as aedefruscio. Measured on VM 106: the install is `/opt/palworld`,
    `palworld.service` runs as `User=steam`, and the directory is
    `drwxr-xr-x steam` -- none of which the drafter was told, because the engine's
    service read never reached a VM. `qm guest exec` answers JSON, which `_probe`
    already unwraps (§17.1304)."""
    from app.modules.remote_cmd import guest_prefix
    return guest_prefix(gid, vm)


def _in_guest_sh(gid: str, vm: bool, *parts) -> str:
    """§17.2354 — a read run by `sh` INSIDE guest ``gid``: every part one quoted word unless it is engine-written
    ``Raw`` syntax (``remote_cmd.script``), then the whole script one quoted `sh -c` word. Nothing a guest reported
    is ever pasted into the text: live (review 2026-12-12) a unit's `WorkingDirectory=/opt/x'&id&'` closed the
    payload's quote and the Proxmox host's shell ran `id`."""
    from app.modules.remote_cmd import in_guest_sh, script
    return in_guest_sh(gid, vm, script(*parts))


def exec_hint(svc) -> str:
    """How the drafter should address this service's guest, in its own words."""
    gid = str(getattr(svc, "guest", "") or "")
    prefix = in_guest(gid, bool(getattr(svc, "vm", False))) if gid.isdigit() else "pct exec N --"
    return prefix + " sh -c '…'"


async def _probe(spec, command: str) -> tuple[Optional[bool], str]:
    """``(ok, output)`` — ``ok`` None when the read did not happen: the runner could not be asked, refused it, timed
    out, or (§17.2057) the guest never answered. Live (RD82, 2026-11-27): `qm guest exec 110 -- sh -c 'ss -tlnp'` on a
    VM with no guest agent printed "No QEMU guest agent configured", came back ``ok``, parsed to no listeners, and
    VM 110 -- twenty services -- was logged as running none (`services=[]`). The output is kept for the record."""
    try:
        from app.modules.assist_local_runner import _plain_output, not_evidence, unwrap_guest_exec
        from app.modules.mcp_client import call_tool
        res = await call_tool(spec, "run_readonly", {"command": command, "timeout_s": 20})
        out = _plain_output(res) or ""
        if not_evidence(out, False, command=command):
            return None, out
        text_out = unwrap_guest_exec(command, out)
        # §17.2173 — a command the guest could not run (exit 126/127: `ss` not installed in a minimal VM) answered
        # nothing about the guest. Through `qm guest exec` that came back ``ok`` (qm itself exited 0) with the
        # shell's "ss: not found", parsed to no listeners, and the guest was recorded as running no services.
        if _did_not_run(text_out):
            return None, text_out
        return (not bool(res.is_error)), text_out
    except Exception as exc:
        logger.warning("service_truth_probe_failed cmd=%r err=%r", command, exc)
        return None, ""


_GUEST_EXIT_RE = re.compile(r"\(guest exit code (\d+)\)\s*$")
_NOT_FOUND_RE = re.compile(r"^(?:/bin/|/usr/bin/)?(?:sh|bash|dash)?:?\s*(?:line\s+)?\d*:?\s*\S+:\s*"
                           r"(?:command )?not found\s*$", re.M)


def _did_not_run(text_out: str) -> bool:
    """§17.2173 — did the shell in the guest fail to RUN the command (exit 126/127, `…: not found`)?"""
    t = str(text_out or "")
    m = _GUEST_EXIT_RE.search(t)
    if m and int(m.group(1)) in (126, 127):
        return True
    body = _GUEST_EXIT_RE.sub("", t).strip()
    return bool(body) and all(_NOT_FOUND_RE.fullmatch(ln.strip()) for ln in body.split("\n") if ln.strip())


MAX_SERVICES = 6


def _norm(s: str) -> str:
    """A service name with the punctuation and case taken out: `ss` says
    `Radarr` and `qbittorrent-nox` where a step says `radarr`, `qBittorrent`."""
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def listeners_in(ss_text: str) -> list[str]:
    """Every process name holding a listening port, in the order `ss` reports them.

    `sshd`, `master` (postfix) and `systemd` are on every guest and name no app.
    """
    out: list[str] = []
    for m in _LISTEN_RE.finditer(str(ss_text or "")):
        for p in _PROC_RE.finditer(m.group("users") or ""):
            name = p.group("proc")
            if name and name not in out and name not in ("sshd", "master", "systemd"):
                out.append(name)
    return out


def pids_in(ss_text: str) -> dict[str, str]:
    """``{process name: pid}`` for every LISTENing process in `ss -tlnp`."""
    out: dict[str, str] = {}
    for proc, pid in listening_processes(ss_text):
        out.setdefault(proc, pid)
    return out


def listening_processes(ss_text: str) -> list[tuple[str, str]]:
    """§17.2173 — ``[(process name, pid)]`` for every LISTENing process, once each, in the order `ss` reports them."""
    out: list[tuple[str, str]] = []
    for m in _LISTEN_RE.finditer(str(ss_text or "")):
        for p in _PROC_RE.finditer(m.group("users") or ""):
            if (p.group("proc"), p.group("pid")) not in out:
                out.append((p.group("proc"), p.group("pid")))
    return out


def _same_service(a: str, b: str) -> bool:
    """Is `a` the name of the thing `b` is? `qbittorrent` IS `qbittorrent-nox`."""
    x, y = _norm(a), _norm(b)
    if len(x) < 4 or len(y) < 4:
        return False
    return x == y or x.startswith(y) or y.startswith(x)


async def guests_of_the_named_services(spec, names: list[str], cts: Optional[dict] = None,
                                       limit: int = 10, reading=None,
                                       vms: Optional[dict] = None,
                                       guest_names: Optional[dict] = None) -> dict:
    """``{service name: guest id}`` for the services a step NAMES, from what listens.

    §17.1356 — the pause measured services only in the step's SUBJECT guest, so a
    step spanning guests drafted blind about the others. Live, 2026-10-04: ADD132
    ("Make Radarr and Sonarr actually drive qBittorrent") was measured in guest
    103 alone — Radarr's — and of the eleven drafter prompts that followed, ONE
    carried the string `qbittorrent-nox` and none carried that service's config
    path. The draft duly said `systemctl restart qbittorrent` (the unit is
    `qbittorrent-nox`) against `/var/lib/qbittorrent/…` (it is
    `/var/lib/qbittorrent-nox/.config/…`), and the engine refused its own block
    for facts it had never been given.

    One `ss -tlnp` per running container — the same read `read_services` opens
    with — is enough: qBittorrent names itself `qbittorrent-nox` there, which no
    guest NAME would have revealed (its container is called `download-client`).

    Unreadable guests are skipped; a name nothing listens as is simply absent.
    """
    wanted = [str(n) for n in (names or []) if str(n).strip()]
    if spec is None or not wanted:
        return {}
    running = [g for g, st in sorted((cts or {}).items()) if str(st) == "running"]
    # §17.1402 — and the running VMs, through their agent: Palworld is in VM 106
    _vm_ids = {g for g, st in (vms or {}).items() if str(st) == "running"}
    running += sorted(_vm_ids)
    # §17.1363 — a guest that is not running is a GAP, not an absence of services
    if reading is not None:
        for g, st in sorted({**(vms or {}), **(cts or {})}.items()):
            if str(st) != "running":
                reading.gap(f"guest {g}", f"{st} — nothing in it could be read")
    found: dict = {}
    swept: list = []
    for gid in running[:limit]:
        if len(found) == len(wanted):
            break
        _cmd = _in_guest_sh(gid, gid in _vm_ids, "ss", "-tlnp")
        ok, ss_text = await _probe(spec, _cmd)
        if not ok:
            if reading is not None:
                reading.gap(f"guest {gid}", _unread_why(_cmd, ok, ss_text))
            continue
        swept.append(str(gid))
        procs = listeners_in(ss_text)
        for name in wanted:
            if name in found:
                continue
            if any(_same_service(name, p) for p in procs):
                found[name] = str(gid)
    # §17.1402 — a process need not carry the service's name: Palworld listens as
    # `PalServer-Linux-Shipping`, so the sweep above never places "palworld". The guest
    # the inventory NAMES for it (`palworld-server`, VM 106) does -- one guest only, and
    # only one that is running; an ambiguous name places nothing.
    for name in wanted:
        if name in found:
            continue
        hits = [str(g) for g, nm in (guest_names or {}).items()
                if str(g) in running and _norm(name) and len(_norm(name)) >= 4
                and _norm(name) in _norm(nm)]
        if len(hits) == 1:
            found[name] = hits[0]
            if reading is not None:
                reading.note(f"{name} is in guest {hits[0]}", "the guest's own name in `qm list`/`pct list`")
    if reading is not None:
        if swept:
            reading.note("what listens in guest(s) " + ", ".join(swept), "ss -tlnp")
        # §17.1363 — a guest the sweep never reached because every service the step
        # names was already placed is NOT a gap: the engine is not ignorant of
        # anything this step needs. The `read:` line above says where it stopped.
        # §17.1363 — a name the sweep looked for and did not find is a NEGATIVE
        # READING, not a gap: the engine did look. Only "I could not look" is a
        # gap, which is the whole distinction this record exists to draw -- and the
        # first draft of it got this wrong, filing nine findings as gaps.
        for name in wanted:
            if name not in found:
                reading.note(f"{name} is not running",
                             "nothing listens as it in any guest that could be read")
    logger.warning("service_guests named=%s found=%s", wanted, found)
    return found


def _unread_why(command: str, ok: Optional[bool], out: str) -> str:
    """Why `command` said nothing about the guest, in the runner's or the guest channel's own words."""
    if ok is None:
        from app.modules.assist_local_runner import not_evidence
        return (not_evidence(out, False, command=command)
                or "the runner could not read `ss -tlnp` in it")
    return "`ss -tlnp` in it answered nothing"


async def read_services(spec, gid: str, units: Optional[list[str]] = None,
                        mentioned: Optional[list[str]] = None, reading=None,
                        vm: bool = False) -> Optional[list[ServiceTruth]]:
    """Measure the services on one running container: what listens, and what each
    listener is. Fail-soft per field. §17.2057 — None when the listeners could not be
    read at all; ``[]`` only when they were read and none of them is a service."""
    if spec is None or not gid:
        return None
    _cmd = _in_guest_sh(gid, vm, "ss", "-tlnp")
    ok, ss_text = await _probe(spec, _cmd)
    if not ok:
        # §17.1363 — an empty list here used to be indistinguishable from "this
        # guest runs nothing". It is a gap, and it is recorded as one.
        why = _unread_why(_cmd, ok, ss_text)
        if reading is not None:
            reading.gap(f"the services in guest {gid}", why)
        logger.info("service_truth_read guest=%s services=None (unread: %s)", gid, why)
        return None
    procs = listeners_in(ss_text)      # §17.1356 — one parser, used by the guest lookup too
    # §17.1368 — and the guest's own address, because a service's port means nothing
    # without the machine it is on. Live, a draft running ON THE HOST called
    # `http://127.0.0.1:7878` for Radarr, which is in container 103: measured,
    # `host->127.0.0.1:7878 = 000`, the host listens on none of those ports, and
    # 103 is 192.168.50.22. The facts said "port 7878 on guest 103" and never said
    # where guest 103 is, so the only address the drafter had was loopback.
    _ok_addr, _addr_text = await _probe(spec, f"{in_guest(gid, vm)} hostname -I")
    _addr = ""
    if _ok_addr:
        _addr = next((w for w in str(_addr_text or "").split()
                      if re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", w)), "")
    # §17.1356 — a name is a CANDIDATE for a unit name, never a unit name. Three
    # sources disagree on purpose: `ss` reports the PROCESS (`Radarr`,
    # `qbittorrent-nox`), the step uses an English word (`qbittorrent`), and the
    # unit is a third thing (`radarr.service`, `qbittorrent-nox.service`) whose
    # name is case-sensitive. Measuring the step's word gave the drafter
    # `qbittorrent.service (inactive)` as a FACT, which it wrote, and which the
    # engine then refused as "not a unit anything the engine holds names"; and
    # resolving to the listener alone loses `Radarr`, because `systemctl show
    # Radarr` is not `radarr.service`. So each name carries its alternatives and
    # `LoadState` picks the one the guest actually has.
    wanted: list[list[str]] = []
    def _add(cands: list[str]) -> None:
        clean = [c for c in dict.fromkeys(cands) if c]
        if clean and not any(set(clean) & set(w) for w in wanted):
            wanted.append(clean)
    # §17.1410 — a listener's PROCESS name need not be its unit's: CT 111's panel
    # listens as `node`, its unit is `control-panel.service`, and `systemctl show node`
    # finds nothing. Live, ADD122's step text stopped naming the panel once its
    # done-condition was rewritten, so nothing else led to the unit -- and every draft
    # guessed `control-panel-backend`, which the rehearsal then refused ("Unit not
    # found"). The pid in `ss -tlnp` names the owning unit: `ps -o unit= -p PID`.
    _pids = pids_in(ss_text)
    # §17.2173 — every listening pid, with the unit that owns it: a service's ports are its OWN pids' ports
    _all_pids = sorted({pid for _proc, pid in listening_processes(ss_text) if pid.isdigit()}, key=int)
    _unit_pids: dict[str, set] = {}
    _unit_of: dict[str, str] = {}
    if _all_pids:
        _okp, _units = await _probe(spec, _in_guest_sh(gid, vm, "ps", "-o", "pid=,unit=", "-p", ",".join(_all_pids)))
        for ln in (str(_units or "").split("\n") if _okp else []):
            bits = ln.split()
            if len(bits) == 2 and bits[0].isdigit() and bits[1].endswith(".service"):
                _unit_pids.setdefault(bits[1], set()).add(bits[0])
                _unit_of[bits[0]] = bits[1]
    # §17.2173 — every listening PROCESS, not every process NAME: two `node` services in one guest are two units
    _pairs = [(n, p) for n, p in listening_processes(ss_text) if n in procs]
    _units_wanted: set[str] = set()
    for p_name, _pid in _pairs:
        _cands = [p_name, p_name.lower()]
        _u = _unit_of.get(_pid, "")
        if not _u and _pids.get(p_name) == _pid and _pid.isdigit():
            _okp, _unit = await _probe(spec, _in_guest_sh(gid, vm, "ps", "-o", "unit=", "-p", _pid))
            _u = str(_unit or "").strip().split("\n")[0].strip() if _okp else ""
        if _u.endswith(".service") and _u not in ("-", ""):
            _unit_pids.setdefault(_u, set()).add(_pid)
            if _u not in _units_wanted:
                _units_wanted.add(_u)
                # a measured unit is its own entry; a bare process name it shares (`node`) is not a reason to drop it
                wanted.append([c for c in dict.fromkeys([_u[: -len(".service")]] + _cands) if c])
            continue
        _add(_cands)
    for name in mentioned or []:
        hit = next((p for p in procs if _same_service(name, p)), "")
        _add([hit, hit.lower(), name] if hit else [name])
    out: list[ServiceTruth] = []
    for cands in wanted[:MAX_SERVICES]:
        base, sh = "", {}
        for cand in cands:
            # §17.2354 — a candidate is a process or unit name the GUEST reported (`ss`, `ps`): a plain name or none
            if not safe_name(cand):
                continue
            ok, show = await _probe(spec, _in_guest_sh(gid, vm, "systemctl", "show", "-p", "Id", "-p", "User",
                                                       "-p", "Group", "-p", "ExecStart", "-p", "FragmentPath",
                                                       "-p", "ActiveState", "-p", "LoadState",
                                                       "-p", "WorkingDirectory", cand))
            if not ok or not show.strip():
                continue
            # §17.1356 — systemctl answers for a unit it has never heard of:
            # ActiveState comes back `inactive`, which reads as a service that
            # exists and is stopped. Measuring every mentioned name in every guest
            # that way produced six phantom facts (`radarr.service (inactive)` on
            # the download client, and so on) beside the three real ones.
            # `LoadState=not-found` is the difference, and it is also what picks
            # the right spelling out of this name's alternatives.
            if (parse_show(show).get("LoadState") or "").strip() == "not-found":
                continue
            base, sh = cand, parse_show(show)
            break
        if not base:
            continue
        unit = safe_name(sh.get("Id")) or f"{base}.service"
        # §17.2354 — every value below is the GUEST's word: a user, a path that fails the allow-list is not read
        user = safe_name(sh.get("User"))
        s = ServiceTruth(guest=str(gid), vm=vm, unit=unit, name=re.sub(r"\.service$", "", unit),
                         state=sh.get("ActiveState") or "", user=user, group=sh.get("Group") or "",
                         argv=sh.get("argv") or "", fragment=sh.get("FragmentPath") or "")
        s.address = _addr
        s.reads["systemctl show"] = unit
        if _addr:
            s.reads["hostname -I"] = _addr
        s.data_dir = safe_path(data_dir_of(s.argv))
        # systemd writes `WorkingDirectory=-/opt/x` or `!/opt/x` for its modifiers; `~` is the user's home
        _wd = str(sh.get("WorkingDirectory") or "").lstrip("-!+")
        s.workdir = safe_path(_wd)
        # §17.2173 — by the unit's own pids first; then by the process name; then by the binary the unit runs
        # (`/usr/bin/node /opt/control-panel/server.js` is `node`, not the last path segment `server.js`)
        _exe = (s.argv.split()[0].rsplit("/", 1)[-1] if s.argv.split() else "")
        s.ports = (ports_of_pids(ss_text, _unit_pids.get(unit)) or ports_of(ss_text, s.name)
                   or ports_of(ss_text, _exe))
        if user:
            ok2, id_text = await _probe(spec, _in_guest_sh(gid, vm, "id", user))
            if ok2:
                _u, s.uid, _g, s.gid = parse_id(id_text)
        cands = config_candidates(s.name, user, s.data_dir, workdir=s.workdir)
        ok3, found = await _probe(spec, _in_guest_sh(gid, vm, "ls", "-1d", *_globs(cands), Raw("2>/dev/null")))
        # §17.2354 — a file name `ls` printed is the guest's word too: only plain paths are read further
        paths = [ln.strip() for ln in (found or "").split("\n") if safe_path(ln.strip())] if ok3 else []
        # §17.1403 — a saved-config directory holds the ENGINE's files too (Engine.ini,
        # Input.ini, forty more): keep only the ones named for this service.
        _w = _norm(s.name)[:6]
        paths = [q for q in paths if "/Saved/Config/" not in q or (_w and _w in _norm(q.rsplit("/", 1)[-1]))]
        # §17.1361 — a service can have SEVERAL config files, and `ls` returns them
        # alphabetically. Live, qBittorrent keeps `qBittorrent.conf` (5 sections,
        # `[Preferences]`, `WebUI\Port=8080`) beside `qBittorrent-data.conf` (1
        # section, no `[Preferences]`), and `-` sorts before `.`, so the facts named
        # the one with no settings in it. ADD132 then wrote the WebUI password into
        # that file, its `sed /^\[Preferences\]/a` matched nothing, and the login
        # check said `Fails.`. Which file holds the settings is measurable: count the
        # `[section]` headers and `key=` lines. All files are kept; the richest leads.
        if len(paths) > 1:
            ok5, counts = await _probe(
                spec, _in_guest_sh(gid, vm, "grep", "-c", "-E", Raw('"^\\[|^[A-Za-z][A-Za-z0-9_.-]*="'), *paths[:8],
                                   Raw("2>/dev/null")))
            if ok5:
                score = {}
                for ln in (counts or "").split("\n"):
                    bits = ln.strip().rsplit(":", 1)
                    if len(bits) == 2 and bits[1].strip().isdigit():
                        score[bits[0].strip()] = int(bits[1].strip())
                if any(score.values()):
                    paths = sorted(paths, key=lambda q: -score.get(q, 0))
                    s.reads["config settings"] = ", ".join(f"{q.rsplit('/', 1)[-1]}={score.get(q, 0)}"
                                                           for q in paths[:4])
        if paths:
            ok4, st_text = await _probe(spec, _in_guest_sh(gid, vm, "stat", "-c", Raw('"%U:%G %a %n"'), *paths[:8]))
            if ok4:
                # §17.1403 — a `Default*` file is the template the server copies FROM, not the file
                # it reads; it never leads, however many keys it has (Palworld's live file is 1 byte).
                paths = [q for q in paths if not _is_template(q)] + [q for q in paths if _is_template(q)]
                s.configs = tuple(paths[:8])
                s.config_stat = {p: (o, m) for o, m, p in parse_stats(st_text)}
                s.reads["stat"] = f"{len(s.config_stat)} config file(s)"
                # §17.1404 — a live settings file that is EMPTY beside a template means the
                # server runs on the template's defaults, and there is no line to edit yet.
                # Live, Palworld's PalWorldSettings.ini is 1 byte; ADD122's draft replaced an
                # `OptionSettings=(…)` that was not there and reported success.
                _tpls = [q for q in s.configs if _is_template(q)]
                if s.configs and not _is_template(s.configs[0]) and _tpls:
                    ok6, size = await _probe(spec, _in_guest_sh(gid, vm, "wc", "-c", Raw("<"), s.configs[0]))
                    if ok6 and str(size or "").strip().isdigit() and int(str(size).strip()) <= 1:
                        s.empty_beside = _tpls[0]
                        s.empty_bytes = int(str(size).strip())
                        s.reads["wc -c"] = f"{s.configs[0].rsplit('/', 1)[-1]} is {s.empty_bytes} byte(s)"
        out.append(s)
    # §17.1363 — the provenance each ServiceTruth already recorded now travels
    # with the facts instead of only into the log, and a name this guest does not
    # have is a gap rather than a silence.
    if reading is not None:
        for s in out:
            reading.absorb(s.reads, prefix=f"{s.name} in guest {gid} · ")
            if len(s.configs) > 1 and not s.reads.get("config settings"):
                reading.gap(f"{s.name}'s config", f"{len(s.configs)} candidate files, "
                                                  f"none scored — the first is named above")
            if not s.configs:
                reading.note(f"{s.name} has no config file",
                             "none of the candidate paths exist on the guest")
            if not s.user:
                reading.note(f"{s.name} runs as root", "its unit names no User=")
        # §17.1363 — `systemctl show` answering `LoadState=not-found` is a reading.
        # It is also noise at per-guest-per-name granularity (nine lines for three
        # services across three guests), and the sweep above already states which
        # guest each named service lives in, so nothing is recorded here.
    logger.info("service_truth_read guest=%s services=%s", gid, [s.name for s in out])
    return out


#: a command that runs INSIDE a guest
_IN_GUEST_RE = re.compile(r"\b(?:pct\s+exec|qm\s+guest\s+exec)\s+(?P<gid>\d{3,5})\b", re.I)
#: an edit to a path
_EDIT_RE = re.compile(r"\b(?:sed\s+-i|tee\s|cat\s*>|printf|echo)\b[^\n]*?(?P<path>/[\w./-]+\.(?:conf|xml|ini|cfg|json|yaml|yml))")
_STOPS_RE = re.compile(r"\bsystemctl\s+stop\s+(?P<unit>[\w@.-]+)", re.I)


#: §17.1358 — what precedes a `:port` in a URL or a host:port pair.
_HOST_PORT_RE = re.compile(
    r"(?:(?P<scheme>[a-z][a-z0-9+.-]*)://)?(?P<host>\[[0-9a-fA-F:]+\]|[A-Za-z0-9_.-]+):(?P<port>\d{2,5})\b")
#: addresses that mean "this machine"
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "0.0.0.0", "::1", "[::1]", "", "*"})  # noqa: S104 — an address compared, not a bind
#: §17.1358 — `"host": "…"` as a JSON field, with or without shell escaping
_JSON_HOST_RE = re.compile(r'\\?"(?:host|hostname|server|address|url)\\?"\s*:\s*\\?"(?P<host>[^"\\]+)')


def _reaches_another_host(seg: str, port: str) -> bool:
    """Is this port reached at some OTHER machine's address?

    §17.1358 — `127.0.0.1:8989` is a claim that the service is HERE; `192.168.50.24:8080`
    or `<QBITTORRENT_IP>:8080` is a claim that it is somewhere else, which is what a
    step wiring two services together must say. A bare port with no host at all
    (`--port 8080`) is local.
    """
    for m in _HOST_PORT_RE.finditer(str(seg or "")):
        if m.group("port") != str(port):
            continue
        host = (m.group("host") or "").strip().lower()
        if host not in _LOCAL_HOSTS:
            return True
    # a placeholder the engine fills with another machine's address
    if re.search(rf"<[A-Z][A-Z0-9_]*>:{re.escape(str(port))}\b", str(seg or "")):
        return True
    # §17.1358 — and the shape the *arr APIs actually use: the host and the port are
    # separate JSON fields, escaped inside a shell-quoted body. Live, ADD132's draft
    # sent `\"host\":\"<QBITTORRENT_IP>\",\"port\":8080` to Radarr, which is the
    # download client's address, correctly stated.
    if re.search(rf'\\?"port\\?"\s*:\s*"?{re.escape(str(port))}"?\b', str(seg or "")):
        for m in _JSON_HOST_RE.finditer(str(seg or "")):
            host = (m.group("host") or "").strip().lower()
            if host and host not in _LOCAL_HOSTS:
                return True
    return False


def values_from_another_guest(commands: list[str], files: Optional[list[dict]],
                             services: list[ServiceTruth]) -> list[dict]:
    """§17.1346 — a command running in one guest using another guest's port or path.

    Live: the root-folder step put both calls inside container 103 — Radarr's, and
    Sonarr's, reading `/var/lib/sonarr/config.xml` and calling `127.0.0.1:8989`.
    Inside 103 there is no sonarr config and nothing listening on 8989, so the
    second call could only fail. The measured services say which machine each value
    belongs to.
    """
    if not services:
        return []
    by_guest: dict[str, list[ServiceTruth]] = {}
    for s in services:
        by_guest.setdefault(s.guest, []).append(s)
    out: list[dict] = []
    texts = [str(c) for c in commands or []] + \
            [str((f or {}).get("content") or "") for f in files or []]
    for t in texts:
        # §17.1376 — the mirrored question, through the same resolver. Asked with
        # its own `pct exec N` line regex this gate was BLIND to a helper-dispatched
        # block: no refusal rather than a wrong one. Only a line whose guest is
        # KNOWN can be judged -- SOME_GUEST means the text does not say which.
        where = where_each_line_runs(t)
        for i, seg in enumerate(t.split("\n"), 1):
            here = where.get(i, THE_HOST)
            if here in (THE_HOST, SOME_GUEST):
                continue
            mine = by_guest.get(here) or []
            for s in services:
                if s.guest == here or not (s.ports or s.data_dir):
                    continue
                hit = next((p for p in s.ports if re.search(rf"[:\s]{p}\b", seg)), "")
                path = s.data_dir if (s.data_dir and s.data_dir in seg) else ""
                if not hit and not path:
                    continue
                if any((hit and hit in o.ports) or (path and path == o.data_dir) for o in mine):
                    continue                       # the same value exists here too
                # §17.1358 — a port reached at ANOTHER HOST's address is not this
                # mistake; it is how services talk. Live, ADD132's correct draft ran
                # `pct exec 103 -- curl … <addr>:8080 …` to register the download
                # client with Radarr, and this gate refused the one thing the step
                # exists to do. The original defect was `127.0.0.1:8989` inside the
                # wrong container, so the discriminator is the HOST in the value: a
                # loopback or bare port is local and wrong, a real address or a name
                # that is not this guest is remote and right.
                if hit and _reaches_another_host(seg, hit):
                    continue
                out.append({"command": seg.strip()[:200], "why": (
                    f"this runs inside guest {here}, and {hit or path} belongs to {s.name} on guest "
                    f"{s.guest} (measured: " + s.says() + f"). Inside {here} there is nothing of {s.name}'s "
                    f"-- the call can only fail. Address {s.name} in ITS guest: "
                    f"`{exec_hint(s)}`, one command per machine.")})
                break
    return out


#: §17.1368 — a loopback target: `http://127.0.0.1:7878`, `localhost:8989`.
_LOOPBACK_PORT_RE = re.compile(
    r"(?:https?://)?(?P<host>127(?:\.\d{1,3}){3}|localhost|\[::1\]|::1)[:/](?P<port>\d{2,5})\b"
    r"|(?:https?://)?(?P<h2>127(?:\.\d{1,3}){3}|localhost)\b[^\n]{0,40}?[\"']?(?P<p2>\d{2,5})\b")
#: a line the HOST runs: not wrapped in `pct exec` / `qm guest exec`
_WRAPPED_RE = re.compile(r"(?<![\w-])(?:pct\s+exec|qm\s+guest\s+exec|lxc-attach)\b", re.I)
#: §17.1368 — a shell PROMPT: these lines are a record of a session, not a draft
_PROMPT_RE = re.compile(r"^[a-z_][\w.-]*@[\w.-]+:[^\n]*[#$]\s", re.M | re.I)

#: §17.1376 — a guest wrapper spelled as an ARGV list rather than a shell word:
#: `["pct", "exec", str(ctid), "--", "sh", "-c", cmd]`, `["lxc-attach","-n",…]`.
_ARGV_EXEC_RE = re.compile(
    r"""["']pct["']\s*,\s*["']exec["']"""
    r"""|["']lxc-attach["']\s*,\s*["']-n["']"""
    r"""|["']qm["']\s*,\s*["']guest["']\s*,\s*["']exec["']""")
#: §17.1376 — a shell function head: `in_guest() {`, `function in_guest {`.
_SH_FUNC_RE = re.compile(r"^\s*(?:function\s+)?(?P<name>[A-Za-z_]\w*)\s*(?:\(\)\s*)?\{\s*$")
#: §17.1376 — the HOST runs a line unless something puts it inside a guest.
THE_HOST = ""
#: §17.1376 — inside a guest, but which one is not decidable from the text.
SOME_GUEST = "?"


def _dispatchers_in_python(src: str) -> dict:
    """§17.1376 — functions in a PYTHON block that run their argument in a guest.

    `pct_exec` carries the literal argv; `api_get`/`api_put`/`read_api_key` reach
    the guest only by calling it, so membership is a FIXPOINT, not a scan. Returns
    {name: index of the parameter that names the guest, or None}.
    """
    import ast
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return _dispatchers_in_text(src)       # §17.1376b — fenced or mixed text
    funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef,
                                                                 ast.AsyncFunctionDef))}
    found: dict = {}
    for name, node in funcs.items():
        seg = ast.get_source_segment(src, node) or ""
        if _ARGV_EXEC_RE.search(seg) or _WRAPPED_RE.search(seg):
            found[name] = _guest_param_index(node, seg)
    changed = True
    while changed:                      # a caller of a dispatcher is a dispatcher
        changed = False
        for name, node in funcs.items():
            if name in found:
                continue
            for sub in ast.walk(node):
                if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                        and sub.func.id in found):
                    found[name] = _guest_param_index(node,
                                                     ast.get_source_segment(src, node) or "")
                    changed = True
                    break
    return found


def _py_funcs_in_text(text: str) -> dict:
    """§17.1376b — `def name(args):` and its indented body, without parsing.

    A model's answer is markdown around code, and a shell block can carry a Python
    heredoc, so `ast.parse` fails on most real text. The question "which machine
    runs this line" must still have an answer there: measured on the 318-trace
    corpus, the AST-only resolver left 10 traces of this same false positive
    standing, every one of them a helper-shaped draft inside a fence.
    """
    lines = text.split("\n")
    out: dict = {}
    for i, ln in enumerate(lines):
        m = re.match(r"^(?P<ind>\s*)(?:async\s+)?def\s+(?P<name>\w+)\s*\((?P<args>[^)]*)\)",
                     ln)
        if not m:
            continue
        ind = len(m.group("ind"))
        j = i + 1
        while j < len(lines):
            nxt = lines[j]
            if nxt.strip() and (len(nxt) - len(nxt.lstrip())) <= ind:
                break
            j += 1
        args = [a.split(":")[0].split("=")[0].strip()
                for a in m.group("args").split(",") if a.strip()]
        args = [a for a in args if a not in ("self", "cls") and not a.startswith("*")]
        out[m.group("name")] = {"args": args, "span": (i + 1, j),
                                "body": "\n".join(lines[i:j])}
    return out


def _dispatchers_in_text(text: str) -> dict:
    """§17.1376b — the same fixpoint as the AST path, over text-found functions."""
    funcs = _py_funcs_in_text(text)
    found: dict = {}
    for name, f in funcs.items():
        if _ARGV_EXEC_RE.search(f["body"]) or _WRAPPED_RE.search(f["body"]):
            found[name] = _guest_arg_index(f["args"])
    changed = True
    while changed:
        changed = False
        for name, f in funcs.items():
            if name in found:
                continue
            if any(re.search(rf"(?<![\w.]){re.escape(d)}\s*\(", f["body"])
                   for d in list(found)):
                found[name] = _guest_arg_index(f["args"])
                changed = True
    return found


def _guest_arg_index(args: list):
    """§17.1376 — which argument names the guest: by NAME first, position as fallback."""
    for i, a in enumerate(args):
        if re.search(r"(?:^|_)(?:ct|ctid|cid|vmid|gid|guest|container|vm)(?:id)?$", a, re.I):
            return i
    return 0 if args else None


def _guest_param_index(node, seg: str):
    """Which parameter of this function names the guest — by NAME, not by position.

    `pct_exec(ctid, cmd)` and `api_get(ctid, port, key, path)` both carry it first,
    but nothing guarantees that, so the parameter whose name reads like a guest id
    wins and position is only the fallback.
    """
    return _guest_arg_index([a.arg for a in getattr(node.args, "args", [])])


def where_each_line_runs(text: str) -> dict:
    """§17.1376 — for each 1-based line of a block: which machine runs it.

    `THE_HOST` (""), a guest id ("103"), or `SOME_GUEST` ("?") when the text says
    a guest but not which. Every gate that needs the answer asks HERE, because
    each one that asked with its own line regex got a different answer.

    Live, 2026-10-05: §17.1375 taught the drafter to send a request body through a
    file, and ADD132's next draft did the whole job in Python — one `pct_exec`
    helper wrapping `subprocess.run(["pct","exec",str(ctid),…])`, and
    `api_get`/`api_put` on top of it. §17.1368 read the source line by line, saw
    `http://127.0.0.1:{port}` with no `pct exec` beside it, and refused three
    correct calls; §17.1358, asking the mirrored question the same way, went blind.
    The machine a line runs on is a property of the BLOCK, not of the line.
    """
    lines = text.split("\n")
    where: dict = {}
    # §17.1377c — a line inside a quote an EARLIER line opened belongs to the
    # command that opened it. `pct exec 103 -- sh -c 'cat > /tmp/b.json <<"JSON"
    # … JSON\ncurl … -d @/tmp/b.json'` is one command running in 103, and reading
    # its later lines as the host's refuses the very shape FILE_RULES recommends.
    open_from = 0                              # line that opened an unclosed quote
    for i, ln in enumerate(lines, 1):
        if open_from:
            where[i] = where.get(open_from, SOME_GUEST)
            if _closes_the_quote(ln, _quote_char(lines[open_from - 1])):
                open_from = 0
            continue
        m = _IN_GUEST_RE.search(ln)
        if m:
            where[i] = m.group("gid")
        elif _WRAPPED_RE.search(ln) or _ARGV_EXEC_RE.search(ln):
            where[i] = SOME_GUEST
        # §17.1377d — and a `\` continuation is the same command too (§17.1373
        # taught this for the gates' own line splitting; the resolver needs it
        # as well). Live: a corpus draft put `pct exec 103 -- curl … \` on one
        # line and its URL four lines down, and the URL read as the host's.
        if not where.get(i) and _continued_from(lines, i):
            prev = where.get(_continued_from(lines, i))
            if prev:
                where[i] = prev
        if where.get(i) and _quote_char(ln):
            open_from = i                      # the wrapper's argument runs on
    for _name, span, gid in _dispatch_calls(text):
        for i in range(span[0], span[1] + 1):
            if where.get(i) in (None, SOME_GUEST):
                where[i] = gid
    for i, gid in _lines_feeding_dispatch(text, _dispatchers_in_python(text)):
        if where.get(i) in (None, SOME_GUEST):
            where[i] = gid
    for (lo, hi), gid in _heredocs_into_a_guest(lines):
        for i in range(lo, hi + 1):
            where[i] = gid
    return where


#: §17.1640 — a heredoc opener: `cat > /tmp/x.sh <<'REMOTE'`, `pct exec 111 -- bash <<EOF`
_HEREDOC_RE = re.compile(r"<<-?\s*(?P<q>['\"]?)(?P<tag>[A-Za-z_]\w*)(?P=q)")
_HEREDOC_TO_FILE_RE = re.compile(r"(?<![\w-])(?:cat\s*>>?|tee\s+(?:-a\s+)?)\s*[\"']?(?P<path>/[^\s\"';|)<]+)")
_PCT_PUSH_INTO_RE = re.compile(r"(?<![\w-])pct\s+push\s+[\"']?(?P<gid>\$\{?\w+\}?|\d{3,5})[\"']?\s+[\"']?(?P<src>/[^\s\"']+)")


def _heredocs_into_a_guest(lines: list) -> list:
    r"""§17.1640 — the lines of a heredoc body that run in a guest, as ((first, last), gid).

    A heredoc's body is not the host's: it is the INPUT of the command that opened it. Fed to
    `pct exec N -- bash`, it runs in N; written to a file by `cat > P` that a later line sends in
    with `pct push N P …`, it runs in N too. That second shape is the engine's own
    `run_in_container` template, so without this every gate asking "which machine runs this line"
    read the step's in-guest commands as the host's. Live (job 5db1b088 T26, 2026-10-18): the
    panel check `BASE = "http://127.0.0.1:3001"`, inside CT 111 where 3001 IS the panel, was
    refused by §17.1368 as a host line reaching a guest's port on loopback.
    """
    text = "\n".join(lines)
    assigned = dict(re.findall(r"(?m)^\s*(\w+)=[\"']?(\d{3,5})[\"']?\s*$", text))
    pushed: dict = {}
    for m in _PCT_PUSH_INTO_RE.finditer(text):
        gid = m.group("gid")
        if not gid.isdigit():
            gid = assigned.get(gid.strip("${}"), "")
        if gid:
            pushed.setdefault(m.group("src"), gid)
    out: list = []
    i = 0
    while i < len(lines):
        m = _HEREDOC_RE.search(lines[i])
        if not m:
            i += 1
            continue
        tag, opener = m.group("tag"), lines[i]
        end = next((j for j in range(i + 1, len(lines)) if lines[j].strip() == tag), None)
        if end is None:
            break                                  # unterminated: leave the rest to the line rules
        g = _IN_GUEST_RE.search(opener[:m.start()])
        f = _HEREDOC_TO_FILE_RE.search(opener[:m.start()])
        gid = g.group("gid") if g else (pushed.get(f.group("path"), "") if f else "")
        if gid and end > i + 1:
            out.append(((i + 2, end), gid))        # 1-based body lines; the outer span covers nested ones
        i = end + 1
    return out


def _continued_from(lines: list, i: int) -> int:
    """§17.1377d — the line that STARTED the logical line ending at `i`, or 0.

    Walks back while each predecessor ends in an unescaped backslash, so a command
    broken over five lines resolves to the machine named on its first.
    """
    j = i - 1
    while j >= 1:
        prev = lines[j - 1].rstrip()
        if not prev.endswith("\\") or prev.endswith("\\\\"):
            return 0 if j == i - 1 else j + 1
        if j == 1 or not lines[j - 2].rstrip().endswith("\\"):
            return j
        j -= 1
    return 0


def _quote_char(line: str) -> str:
    """§17.1377c — the quote this line leaves OPEN, or "" when it is balanced."""
    q = ""
    k = 0
    while k < len(line):
        c = line[k]
        if c == "\\" and q != "'":
            k += 2
            continue
        if q:
            if c == q:
                q = ""
        elif c in "\"'":
            q = c
        k += 1
    return q


def _closes_the_quote(line: str, q: str) -> bool:
    """§17.1377c — does this line close a quote `q` that was already open.

    §17.1646 — closed AT THE END of the line, not at its first quote character: `'\\''` inside a single-quoted
    payload closes the quote, adds a literal `'` and REOPENS it, so the payload goes on. Live (job 5db1b088 RK1): the
    engine's own `pct exec 103 -- python3 -c '…'` program has `'\\''` on most lines, and every line after the first
    one read as the HOST's -- §17.1368 refused its in-guest `127.0.0.1:7878` and `:9696`."""
    if not q:
        return True
    state, k = q, 0
    while k < len(line):
        c = line[k]
        if c == "\\" and state != "'":
            k += 2
            continue
        if state:
            if c == state:
                state = ""
        elif c in "\"'":
            state = c
        k += 1
    return state == ""


def _dispatch_calls(text: str) -> list:
    """§17.1376 — every call to a guest-dispatching helper: (name, (first, last), guest)."""
    out: list = []
    py = _dispatchers_in_python(text)
    if py:
        import ast
        try:
            tree = ast.parse(text)
        except SyntaxError:
            tree = None
            out.extend(_dispatch_calls_in_text(text, py))
        for node in ast.walk(tree) if tree else []:
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            idx = py.get(node.func.id, False)
            if idx is False:
                continue
            gid = SOME_GUEST
            if idx is not None and len(node.args) > idx:
                a = node.args[idx]
                if isinstance(a, ast.Constant) and isinstance(a.value, (int, str)):
                    gid = str(a.value)
            out.append((node.func.id, (node.lineno, node.end_lineno or node.lineno), gid))
    for name, span in _sh_functions(text):
        body = "\n".join(text.split("\n")[span[0] - 1:span[1]])
        if not (_WRAPPED_RE.search(body) or _ARGV_EXEC_RE.search(body)):
            continue
        for i, ln in enumerate(text.split("\n"), 1):
            if span[0] <= i <= span[1]:
                continue                       # the definition, not a call
            m = re.match(rf"^\s*{re.escape(name)}\s+(?P<a>\S+)", ln)
            if not m:
                continue
            a = m.group("a").strip("\"'")
            out.append((name, (i, i), a if a.isdigit() else SOME_GUEST))
    return out


def _dispatch_calls_in_text(text: str, dispatchers: dict) -> list:
    """§17.1376b — a call to a dispatcher and the lines it spans, without an AST.

    A call's arguments carry the text sent into the guest, and in real drafts the
    call spans several lines, so the span is read by balancing the parentheses from
    the opening one -- the same job `end_lineno` does on the AST path.
    """
    lines = text.split("\n")
    defs = _py_funcs_in_text(text)
    out: list = []
    for name, idx in dispatchers.items():
        own = (defs.get(name) or {}).get("span")
        for m in re.finditer(rf"(?<![\w.]){re.escape(name)}\s*\(", text):
            first = text.count("\n", 0, m.start()) + 1
            if own and own[0] <= first <= own[1] and text[m.end() - 1:m.end()] == "(" \
                    and re.match(rf"^\s*(?:async\s+)?def\s+{re.escape(name)}\b",
                                 lines[first - 1]):
                continue                       # the definition, not a call
            depth, k = 0, m.end() - 1
            while k < len(text):
                if text[k] == "(":
                    depth += 1
                elif text[k] == ")":
                    depth -= 1
                    if depth == 0:
                        break
                k += 1
            last = text.count("\n", 0, min(k, len(text) - 1)) + 1
            gid = SOME_GUEST
            if idx is not None:
                arg = text[m.end():k].split(",")[idx] if \
                    len(text[m.end():k].split(",")) > idx else ""
                a = arg.strip().strip("\"'")
                if a.isdigit():
                    gid = a
            out.append((name, (first, last), gid))
    return out


def _lines_feeding_dispatch(text: str, dispatchers: dict) -> list:
    """§17.1376c — lines whose TEXT flows into a guest, not lines sitting inside one.

    Measured on the corpus: the drafts build the command into a variable and pass
    it to the dispatcher on the NEXT line --

        cmd = f"curl -s -H 'X-Api-Key: {key}' http://127.0.0.1:{port}/api/v3/…"
        out = run_pct(ct, cmd)

    so no call span covers the loopback and a span-only resolver still reads line 1
    as the host's. What makes that line guest-side is that its value reaches
    `run_pct`. The same shape in shell is `CMD=…` consumed by `pct exec N -- "$CMD"`.
    Returns [(line number, guest)].
    """
    out: list = []
    lines = text.split("\n")
    scopes = [(f["span"], f["body"]) for f in _py_funcs_in_text(text).values()]
    scopes.append(((1, len(lines)), text))      # module level, and shell
    for (lo, hi), body in scopes:
        fed: dict = {}
        for name in dispatchers:
            for m in re.finditer(rf"(?<![\w.]){re.escape(name)}\s*\(", body):
                depth, k = 0, m.end() - 1
                while k < len(body):
                    if body[k] == "(":
                        depth += 1
                    elif body[k] == ")":
                        depth -= 1
                        if depth == 0:
                            break
                    k += 1
                for ident in re.findall(r"(?<![\w.])([A-Za-z_]\w*)(?!\s*[\w(])",
                                        body[m.end():k]):
                    fed.setdefault(ident, SOME_GUEST)
        for i, ln in enumerate(lines[lo - 1:hi], lo):
            # §17.1376c — a shell wrapper consumes `"$CMD"`; a Python one a bare name
            m = re.match(r"^\s*(?:export\s+|local\s+)?(?P<v>[A-Za-z_]\w*)\s*(?:\+)?=",
                         ln)
            if not m:
                continue
            v = m.group("v")
            if v in fed:
                out.append((i, fed[v]))
                continue
            # §17.1376c — or consumed by the WRAPPER itself: `pct exec N -- "$CMD"`
            # in shell, and `['pct','exec',str(ct),'--','sh','-c', curl_cmd]` in
            # Python, where the variable never passes through a call's parens.
            wrappers = "\n".join(l for l in lines[lo - 1:hi]
                                  if _WRAPPED_RE.search(l) or _ARGV_EXEC_RE.search(l))
            if re.search(rf"\$\{{?{re.escape(v)}\b", wrappers) or \
                    re.search(rf"(?<![\w.$]){re.escape(v)}(?![\w(])", wrappers):
                out.append((i, SOME_GUEST))
    return out


def _sh_functions(text: str) -> list:
    """§17.1376 — shell function definitions as (name, (first line, last line))."""
    lines = text.split("\n")
    out: list = []
    i = 0
    while i < len(lines):
        m = _SH_FUNC_RE.match(lines[i])
        if m:
            depth = lines[i].count("{") - lines[i].count("}")
            j = i + 1
            while j < len(lines) and depth > 0:
                depth += lines[j].count("{") - lines[j].count("}")
                j += 1
            out.append((m.group("name"), (i + 1, min(j, len(lines)))))
            i = j
            continue
        i += 1
    return out



#: §17.1502 — a loopback target with a literal port: `http://127.0.0.1:9696`,
#: `localhost:8080`, `http://[::1]:7878`. The port is what names the guest.
_LOOPBACK_LITERAL_PORT_RE = re.compile(
    r"(?:https?://)?(?:127(?:\.\d{1,3}){3}|localhost|\[::1\]):(\d{2,5})\b")


def _sq_word(s: str) -> str:
    """`s` as one single-quoted shell word (close/escape/reopen each quote)."""
    return "'" + str(s).replace("'", "'\\''") + "'"


def port_owners(services) -> dict:
    """§17.2358 — ``{port: [service, …]}``, one service per GUEST, in measurement order. A port two guests both
    listen on (qBittorrent and a panel on 8080, Caddy and Pi-hole on 80) has two owners; `setdefault` kept the first
    one read, and a loopback call was moved into whichever guest that happened to be."""
    out: dict = {}
    for s in services or []:
        for p in (getattr(s, "ports", ()) or ()):
            lst = out.setdefault(str(p), [])
            if str(getattr(s, "guest", "") or "") not in {str(getattr(o, "guest", "") or "") for o in lst}:
                lst.append(s)
    return out


def send_loopback_into_its_guest(
        commands: list[str], verify: list[str], services: list,
) -> tuple[list[str], list[str], list[dict]]:
    r"""§17.1502 — a host-side command that reaches a guest's port on loopback is
    wrapped to run INSIDE that guest, using the port→guest map the engine measured.

    Live (job c75d77fa T5v2, 2026-10-12): the "Verify testable" step drafted
    `curl -s "http://localhost:9696/api/v1/indexer" -H "X-Api-Key: $(cat
    /var/lib/prowlarr/config.xml | grep …)"` as a HOST command. Prowlarr listens
    inside guest 102, not on the host loopback, so `loopback_on_the_host`
    (§17.1368) refused it — and its own config read is inside that guest too. The
    engine measured which guest owns 9696, so it repairs the target instead of
    parking: the whole command runs in guest 102, where both the port and the
    config live.

    Narrow and provable: a SINGLE command, not already reaching a guest
    (`pct exec` / `qm guest exec` / `ssh`), whose literal loopback port(s) all
    belong to ONE measured guest. Anything ambiguous (two guests' ports, a port
    in a variable) is left to the §17.1368 refusal."""
    if not services:
        return list(commands or []), list(verify or []), []
    owners = port_owners(services)                  # §17.2358 — EVERY service on a port, not the first one read
    if not owners:
        return list(commands or []), list(verify or []), []

    moved: set = set()

    def fix(seq: list[str]) -> tuple[list[str], int]:
        out, n = [], 0
        for c in seq or []:
            line = str(c)
            if ("\n" in line
                    or re.search(r"(?<![\w.-])(?:pct\s+exec|qm\s+guest\s+exec)\s+\d", line)
                    or re.search(r"(?<![\w.-])ssh\b", line)):
                out.append(c)                   # multi-line, or already reaches a guest
                continue
            ports = {m.group(1) for m in _LOOPBACK_LITERAL_PORT_RE.finditer(line)}
            guest_ports = [p for p in ports if p in owners]
            if not guest_ports:
                out.append(c)
                continue
            guests = {str(getattr(o, "guest", "") or "") for p in guest_ports for o in owners[p]}
            if len(guests) != 1 or not next(iter(guests)):
                out.append(c)                   # ambiguous or no guest id: leave it to the refusal
                continue
            svc = owners[guest_ports[0]][0]
            prefix = in_guest(getattr(svc, "guest", ""), bool(getattr(svc, "vm", False)))
            out.append(f"{prefix} sh -c {_sq_word(line)}")
            n += 1
            moved.add(f"{getattr(svc, 'name', '?')}:{guest_ports[0]} (guest {getattr(svc, 'guest', '?')})")
        return out, n

    out_cmds, nc = fix(commands)
    out_verify, nv = fix(verify)
    notes: list[dict] = []
    if nc or nv:
        notes.append({"why": (
            "a connectivity check reached a service on the HOST's loopback, but the engine measured that "
            "port inside a guest (" + "; ".join(sorted(moved)) + "); wrapped the call to run inside that "
            "guest, where both the port and its config live (§17.1502).")})
    return out_cmds, out_verify, notes


_PCT_PUSH_FILE_RE = re.compile(r"(?<![\w-])pct\s+push\s+(?P<gid>\d{3,5})\s+(?P<src>/\S+)\s+(?P<dst>/\S+)")


def pushed_and_run_in(commands: Optional[list[str]]) -> dict:
    """§17.1723b — ``{host path: guest id}`` for a file the block `pct push`es into a guest and then runs there
    (`pct exec N -- python3|bash|sh <dst>`). Live (job e5e22b92 SG1's redraft): `pct push 104 /tmp/grab_s3.py
    /tmp/grab_s3.py` and `pct exec 104 -- python3 /tmp/grab_s3.py` -- the program's `127.0.0.1:8989` was refused as a
    line that "runs on the HOST", while every line of it runs in Sonarr's own guest."""
    text = "\n".join(str(c) for c in commands or [])
    out: dict = {}
    for m in _PCT_PUSH_FILE_RE.finditer(text):
        run = re.compile(rf"(?<![\w-])pct\s+exec\s+{m.group('gid')}\s+--\s+(?:python3?|bash|sh)\s+"
                         rf"{re.escape(m.group('dst'))}(?![\w./-])")
        if run.search(text):
            out[m.group("src")] = m.group("gid")
    return out


def loopback_on_the_host(commands: list[str], files: Optional[list[dict]],
                         services: list) -> list[dict]:
    r"""§17.1368 — a block running ON THE HOST reaching a guest's port on loopback.

    §17.1358 judges the same mistake the other way round: a guest's port used
    INSIDE a different guest. It finds the guest from `pct exec N --` on the line,
    so a call with no such wrapper — a `curl` in a host-side script, or
    `urllib.request.urlopen` in a Python file the host runs — is invisible to it.
    Gate one end and the other stays open ([[feedback_structural_fix_gate_both_ends]]).

    Live, 2026-10-04: ADD132's ninth draft moved to Python and `urllib` (which
    correctly solved §17.1367's quoting problem) and called
    `http://127.0.0.1:7878/api/v3/downloadclient` from a script the runner executes
    on the Proxmox host. Measured:

        host -> 127.0.0.1:7878 = 000      host -> 127.0.0.1:8989 = 000
        the host listens on none of those ports
        container 103 = 192.168.50.22      container 104 = 192.168.50.23

    The frame carried `suggested: run` and no refusals.
    """
    if not services:
        return []
    owners = port_owners(services)                  # §17.2358 — every guest that holds a port is named
    by_port = {p: o[0] for p, o in owners.items()}
    if not by_port:
        return []
    texts = [str(c) for c in commands or []] + \
            [str((f or {}).get("content") or "") for f in files or []]
    inside = pushed_and_run_in(commands)                       # §17.1723b
    file_guest = {len(commands or []) + i: inside.get(str((f or {}).get("path") or ""))
                  for i, f in enumerate(files or [])}
    # §17.1368 — judged over the whole BLOCK, because the loopback and the port are
    # usually on different lines. Live, the draft built
    # `url = f"http://127.0.0.1:{port}/api/v3/downloadclient"` and passed the
    # literal from elsewhere: `get_download_client(103, radarr_key, 7878)`. A
    # line-at-a-time rule saw a loopback with no port and a port with no loopback,
    # and refused nothing.
    named = [p for p in by_port if re.search(rf"(?<![\w.]){re.escape(p)}(?![\w.])",
                                             "\n".join(texts))]
    out: list[dict] = []
    seen: set = set()
    for ti, t in enumerate(texts):
        gid = file_guest.get(ti)
        if gid:
            # §17.1723b — a file the block pushes into guest N and runs there: every line runs in N, so a loopback
            # port is right when N's own service holds it, and wrong only when another guest's does
            for ln in t.split("\n"):
                for m in _LOOPBACK_PORT_RE.finditer(ln):
                    port = m.group("port") or m.group("p2") or ""
                    svc = by_port.get(port)
                    if (not svc or port in seen
                            or {str(getattr(o, "guest", "") or "") for o in owners[port]} & {"", gid}):
                        continue
                    seen.add(port)
                    out.append({"command": ln.strip()[:200], "why": (
                        f"this file runs inside guest {gid} (the block pushes it there and runs it) and reaches port "
                        f"{port} on loopback, but {port} belongs to {getattr(svc, 'name', 'a service')} in guest "
                        f"{getattr(svc, 'guest', '?')} (measured: " + (svc.says() if hasattr(svc, "says") else "")
                        + f"). Run the file in that guest instead, with `{exec_hint(svc)}` (§17.1723b).")})
            continue
        # §17.1368 — a TRANSCRIPT is not a block. T20's record is a session inside
        # container 105 (`root@download-client:~# … curl -I http://localhost:8080`)
        # where that line was right; judged as a host-side draft it reads wrong.
        # A prompt marker says the lines already ran somewhere, and where.
        if _PROMPT_RE.search(t):
            continue
        # §17.1376 — ONE resolver answers "which machine runs this line", and it
        # resolves the block's own helpers. A line regex could only see a literal
        # `pct exec` beside the URL, so a Python block that wraps `pct exec` in a
        # function had every call read as the host's.
        runs_on = where_each_line_runs(t)
        for i, ln in enumerate(t.split("\n"), 1):
            s_line = ln.strip()
            if s_line.startswith("#") or runs_on.get(i, THE_HOST) != THE_HOST:
                continue                       # the guest runs this line, not the host
            hits = [(m.group("port") or m.group("p2") or "")
                    for m in _LOOPBACK_PORT_RE.finditer(ln)]
            if not hits and re.search(r"(?:https?://)?(?:127(?:\.\d{1,3}){3}|localhost|\[::1\])", ln):
                hits = [""]                    # a loopback whose port is a variable
            for port in hits:
                for cand in ([port] if port else named):
                    svc = by_port.get(cand)
                    if not svc or cand in seen:
                        continue
                    seen.add(cand)
                    port = cand
                    where = getattr(svc, "address", "") or ""
                    _also = "".join(
                        f"; it is ALSO held by {getattr(o, 'name', 'a service')} in guest {getattr(o, 'guest', '?')}"
                        for o in owners[port][1:])                  # §17.2358 — every owner, in the refusal
                    out.append({"command": s_line[:200], "why": (
                        f"this line runs on the HOST and reaches port {port} on loopback, and {port} belongs "
                        f"to {getattr(svc, 'name', 'a service')} in guest {getattr(svc, 'guest', '?')} "
                        f"(measured: " + (svc.says() if hasattr(svc, "says") else "") + f"){_also}. The host does not "
                        f"listen on it -- live (§17.1368), `host->127.0.0.1:{port}` answered `000` and the "
                        f"host's own `ss -tlnp` has nothing on that port. "
                        + (f"Reach it at {where}:{port}, which is guest "
                       f"{getattr(svc, 'guest', '?')}'s measured address, "
                       if where else "Reach it at that guest's own address, ")
                        + f"or run the call inside the guest with "
                      f"`{exec_hint(svc)}`.")})
    return out


#: §17.1377 — a request body (or any file) handed to a command by PATH.
_FILE_READ_RE = re.compile(
    r"(?<![\w-])(?:-d|--data|--data-raw|--data-binary|--json|-T|--upload-file)"
    r"(?![\w-])\s*[\"']?@?(?P<p>/[^\s\"';|)]+)"
    r"|(?<![\w>])<\s*[\"']?(?P<p2>/[^\s\"';|)]+)")
#: §17.1377b — a TRANSFER puts the file on the other machine: `pct push 103 SRC DEST`
#: lands DEST inside 103, `pct pull 103 SRC DEST` lands DEST on the host, and
#: `docker cp SRC name:DEST` lands DEST in the container. Measured: without this,
#: a correct corpus draft that pushed its payload into guest 103 was refused twice.
_PCT_PUSH_RE = re.compile(
    r"(?<![\w-])pct\s+(?P<dir>push|pull)\s+(?P<gid>\d+)\s+(?P<a>\S+)\s+(?P<b>\S+)")
_DOCKER_CP_RE = re.compile(
    r"(?<![\w-])docker\s+cp\s+(?P<a>\S+)\s+(?P<b>\S+)")
#: §17.1377 — and the ways a block CREATES one.
_FILE_WRITE_RE = re.compile(
    r">>?\s*[\"']?(?P<p>/[^\s\"';|)]+)"
    r"|(?<![\w-])tee\s+(?:-a\s+)?[\"']?(?P<p2>/[^\s\"';|)]+)"
    r"|open\(\s*[\"'](?P<p3>/[^\"']+)[\"']\s*,\s*[\"'][wa]")


def _outside_quotes_and_substitutions(line: str, at: int) -> bool:
    r"""§17.1377f — is `at` at the line's own level: no open quote, no open `$(`.

    Quoting restarts inside a command substitution, so a flat quote scan mis-pairs
    `COUNT="$(qm guest exec 106 -- sh -c "wc -l < /home/u/.ssh/authorized_keys")"`
    and reads that `<` as the host's when the GUEST performs it. Measured on the
    corpus: without the `$(` depth this was one false refusal.
    """
    q = ""
    depth = 0
    k = 0
    while k < at and k < len(line):
        c = line[k]
        if c == "\\" and q != "'":
            k += 2
            continue
        if q == "'":
            if c == "'":
                q = ""
        elif c == "$" and line[k + 1:k + 2] == "(":
            depth += 1
            k += 2
            continue
        elif depth and c == ")":
            depth -= 1
        elif q:
            if c == q:
                q = ""
        elif c in "\"'":
            q = c
        k += 1
    return not q and depth == 0


def _redirection_is_the_outer_shells(line: str, at: int) -> bool:
    r"""§17.1377e — a `<` or `>` the DISPATCHING shell performs, not the guest.

    The engine's own VM template is the case:

        qm guest exec "$GID" … -- bash -c "cat > /root/.scaffold_step.sh" < /tmp/in_vm_106_remote.sh

    The host's shell opens `/tmp/in_vm_106_remote.sh` and feeds it to `qm guest
    exec` as stdin; nothing inside the VM ever sees that path. Likewise
    `pct exec 103 -- curl … > /tmp/out.json` writes on the host. A `-d @path` is
    the opposite: that argument is interpreted by the program inside the guest.

    So a redirection counts as the outer shell's when it sits OUTSIDE the quoted
    argument on a line that dispatches into a guest.
    """
    if not (_WRAPPED_RE.search(line) or _ARGV_EXEC_RE.search(line)):
        return False
    return _outside_quotes_and_substitutions(line, at)


def a_file_read_on_another_machine(commands: list[str],
                                   files: Optional[list[dict]]) -> list[dict]:
    r"""§17.1377 — a file written on one machine and read on another.

    §17.1375 taught the drafter to send a request body through a file instead of a
    shell word, and §17.1376 let the correct draft through. The next draft took the
    lesson one machine off (live, 2026-10-05, ADD132):

        python3 - <<'EOF'                                   # on the HOST
        … json.dump(client, open('/tmp/radarr_dc_update.json', 'w'))
        EOF
        pct exec 103 -- sh -c 'curl … -d @/tmp/radarr_dc_update.json …'   # in 103

    The guest's `/tmp` is not the host's, so curl inside 103 cannot see the file it
    was handed. Nothing refused it: the body WAS in a file, and every line ran where
    it claimed to. What was wrong is that the writer and the reader are on different
    machines -- a question only §17.1376's resolver can answer.

    The file CHANNEL counts as a host write: the runner lays those down beside the
    block, on the machine that runs it.
    """
    texts = [str(c) for c in commands or []] + \
            [str((f or {}).get("content") or "") for f in files or []]
    channel = {str((f or {}).get("path") or "") for f in files or []}
    channel.discard("")
    out: list[dict] = []
    seen: set = set()
    # §17.1648 — what is written is the BLOCK's, in order: each command is its own runner call, so a writer and its
    # reader are usually two commands. Live (T10's redraft): `pct exec 103 -- sh -c '…' | tee /tmp/radarr_dc.json`
    # (the host's shell runs that `tee`) and then `pct exec 103 -- sh -c 'curl … -d @/tmp/radarr_dc.json …'` -- judged
    # one command at a time, the writer and the reader were never compared.
    wrote: dict = {}
    for t in texts:
        if _PROMPT_RE.search(t):
            continue                           # a transcript, not a draft
        runs_on = where_each_line_runs(t)
        for i, ln in enumerate(t.split("\n"), 1):
            if ln.strip().startswith("#"):
                continue
            for m in _FILE_WRITE_RE.finditer(ln):
                path = m.group("p") or m.group("p2") or m.group("p3") or ""
                if not path:
                    continue
                at = runs_on.get(i, THE_HOST)
                if (m.group("p") or m.group("p2")) and _redirection_is_the_outer_shells(ln, m.start()):
                    at = THE_HOST              # §17.1377e — `pct exec … > /tmp/x`; §17.1648 — and `pct exec … | tee /tmp/x`
                wrote.setdefault(path, at)
            # §17.1377b — a transfer is a write on the DESTINATION machine, and it
            # overrides an earlier host-side write of the same path.
            for m in _PCT_PUSH_RE.finditer(ln):
                dest = m.group("b")
                wrote[dest] = m.group("gid") if m.group("dir") == "push" else THE_HOST
            for m in _DOCKER_CP_RE.finditer(ln):
                a, b = m.group("a"), m.group("b")
                if ":" in b and not b.startswith("/"):
                    wrote[b.split(":", 1)[1]] = SOME_GUEST
                elif ":" in a and not a.startswith("/"):
                    wrote[b] = runs_on.get(i, THE_HOST)
        for i, ln in enumerate(t.split("\n"), 1):
            if ln.strip().startswith("#"):
                continue
            for m in _FILE_READ_RE.finditer(ln):
                path = m.group("p") or m.group("p2") or ""
                if not path or path in seen:
                    continue
                here = runs_on.get(i, THE_HOST)
                if m.group("p2") and _redirection_is_the_outer_shells(ln, m.start()):
                    here = THE_HOST            # §17.1377e — the dispatcher's shell
                if path in wrote:
                    there = wrote[path]
                elif path in channel:
                    there = THE_HOST           # the runner writes the channel here
                else:
                    continue                   # nothing in the block creates it
                if not _across_machines(there, here):
                    continue
                seen.add(path)
                out.append({"command": ln.strip()[:200], "why": (
                    f"`{path}` is written on {_machine_words(there)} and read on "
                    f"{_machine_words(here)}, and those are different filesystems -- the "
                    f"reader cannot see the file. Live (§17.1377), ADD132's draft built the "
                    f"request body on the host and then ran `curl … -d @{path}` inside the "
                    f"guest, where that path does not exist. Create the file ON the machine "
                    f"that reads it (`pct exec N -- sh -c 'cat > " + path + " <<'JSON'\n"
                    "…\nJSON'`), or hand the body over stdin with `-d @-` so no path is "
                    "involved at all.")})
    return out


def _across_machines(a: str, b: str) -> bool:
    """§17.1377 — two machines that are decidably different.

    `SOME_GUEST` against a named guest is not a claim: the text does not say which
    guest, so it may well be the same one.
    """
    if a == b:
        return False
    if THE_HOST in (a, b):
        return True                            # the host and any guest always differ
    return SOME_GUEST not in (a, b)


def _machine_words(m: str) -> str:
    return ("the host" if m == THE_HOST else
            "a guest" if m == SOME_GUEST else f"guest {m}")


#: `const PALWORLD_CONFIG = '/opt/…'`, `PALWORLD_CONFIG="/opt/…"`: a string constant a later line interpolates
_CONST_RE = re.compile(r"(?:\b(?:const|let|var)\s+)?\b([A-Z][A-Z0-9_]{2,})\s*=\s*['\"]([^'\"\n]+)['\"]")
#: sudo carrying the WRITE itself, not just a command beside it
_SUDO_WRITES_RE = re.compile(r"\bsudo\s+(?:-\S+\s+)*(?:-u\s+\S+\s+)?(?:tee|dd|install|cp|mv|sh\s+-c|bash\s+-c)\b")


def with_constants(text: str) -> str:
    """`${NAME}` / `$NAME` replaced by the string constant the same text assigns to NAME."""
    out = str(text or "")
    for name, val in dict(_CONST_RE.findall(out)).items():
        # §17.2357 — the value is TEXT, not a replacement template: `"^\d+ lines"` raised `bad escape \d` and the
        # four service gates that call this were dropped for the whole draft; `\1` was silently rewritten
        out = re.sub(r"\$\{" + re.escape(name) + r"\}|\$" + re.escape(name) + r"\b", lambda _m, v=val: v, out)
    return out


def a_redirect_sudo_does_not_cover(commands: list[str], files: Optional[list[dict]],
                                   services: Optional[list]) -> list[dict]:
    """§17.1405 — `sudo x && printf … > FILE`: the redirect is the calling shell's, not sudo's.

    Live, 2026-10-06, ADD122's draft wrote the Palworld settings with
    `sudo systemctl stop palworld.service && printf '%s' … > ${PALWORLD_CONFIG} &&
    sudo systemctl start palworld.service`, over ssh as aedefruscio. Measured:
    the file is `steam:steam 644`. sudo covers the two systemctl calls; the `>` is
    done by aedefruscio's own shell, and is refused (Permission denied). The
    block's author knew the work needed privilege -- it used sudo -- which is
    exactly when this mistake is made.
    """
    owned = {}
    for svc in services or []:
        for path, (owner, mode) in (getattr(svc, "config_stat", None) or {}).items():
            user = str(owner or "").split(":", 1)[0]
            if user and user != "root":
                owned[str(path)] = (str(owner), str(mode), getattr(svc, "name", ""))
    if not owned:
        return []
    out: list[dict] = []
    texts = [str(c) for c in commands or []] + [str((f or {}).get("content") or "") for f in files or []]
    # §17.1405b — a program that ssh's to the service's guest as a user who neither
    # owns the config nor is root. Live, ADD122's next draft dropped sudo altogether:
    # `ssh aedefruscio@192.168.50.106 'printf … > PalWorldSettings.ini'`, `cp DEFAULT
    # CONFIG`, `systemctl stop palworld.service` -- every one refused on VM 106, and
    # the gate above (which needs a `sudo` somewhere to fire) said nothing.
    addrs = {str(getattr(svc, "address", "") or ""): svc for svc in services or [] if getattr(svc, "address", "")}
    for t in texts:
        rt = with_constants(t)
        users = {m.group(1) for a in addrs for m in re.finditer(r"\b([a-z_][a-z0-9_.-]*)@" + re.escape(a) + r"\b", rt)}
        users = {u for u in users if u != "root"}
        if not users:
            continue
        for line in rt.split("\n"):
            if line.lstrip().startswith(("#", "//")) or _SUDO_WRITES_RE.search(line):
                continue
            for path, (owner, mode, name) in owned.items():
                o_user = owner.split(":", 1)[0]
                strangers = sorted(u for u in users if u != o_user)
                if not strangers:
                    continue
                writes = re.search(r"(?<![<>&\d])>>?\s*['\"]?" + re.escape(path) + r"(?![\w./-])", line) or \
                    re.search(r"(?<!sudo )\b(?:cp|mv|tee|install)\b[^\n;&|]*\s['\"]?" + re.escape(path) + r"(?![\w./-])", line)
                if writes:
                    out.append({"command": line.strip()[:200], "why": (
                        f"this writes {path} over ssh as `{strangers[0]}`, and the file is `{owner} {mode}` "
                        f"(measured, {name}): `{strangers[0]}` is neither its owner nor root, so the write is "
                        f"refused (Permission denied) while the program reports what it meant to write. Put the "
                        f"WRITE under sudo with the content on stdin -- `sudo tee {path} >/dev/null` (or "
                        f"`sudo -u {o_user} tee {path}`) -- or ssh as `{o_user}`.")})
                    return out
            m = re.search(r"(?<!sudo )\bsystemctl\s+(start|stop|restart|reload|enable|disable)\s+(\S+)", line)
            if m:
                out.append({"command": line.strip()[:200], "why": (
                    f"`systemctl {m.group(1)} {m.group(2)}` runs over ssh as `{sorted(users)[0]}`, who is not root: "
                    f"systemd refuses it (Interactive authentication required). Prefix it with `sudo`.")})
                return out
    for t in texts:
        if "sudo" not in t:
            continue
        for line in with_constants(t).split("\n"):
            if line.lstrip().startswith(("#", "//")) or _SUDO_WRITES_RE.search(line):
                continue
            for path, (owner, mode, name) in owned.items():
                if re.search(r"(?<![<>&\d])>>?\s*['\"]?" + re.escape(path) + r"(?![\w./-])", line):
                    out.append({"command": line.strip()[:200], "why": (
                        f"`> {path}` is done by the calling shell, not by sudo: sudo in this block covers the "
                        f"command it prefixes, and the redirect runs as whoever the shell is -- while {path} is "
                        f"`{owner} {mode}` (measured, {name}). Permission denied, and the step reports what it "
                        f"meant to write. Put the WRITE under sudo, with the content on stdin: "
                        f"`… | sudo tee {path} >/dev/null` (or `sudo -u {owner.split(':')[0]} tee {path}`).")})
                    return out
    return out


def edits_a_config_the_service_rewrites(commands: list[str], files: Optional[list[dict]],
                                        services: list[ServiceTruth]) -> list[dict]:
    """§17.1346 — editing a config the service itself writes, while it runs.

    Live (§17.1343): qBittorrent's conf is `qbittorrent-nox:qbittorrent-nox 664`,
    so the service rewrites the whole file on shutdown and the edit made while it
    ran was replaced on restart. The run reported success and changed nothing. A
    config NOT writable by the service (root-owned, service running as its own
    user) is left alone.
    """
    out: list[dict] = []
    owns = [s for s in services if s.configs]
    if not owns:
        return []
    joined = "\n".join([str(c) for c in commands or []] +
                       [str((f or {}).get("content") or "") for f in files or []])
    stopped = {m.group("unit").replace(".service", "") for m in _STOPS_RE.finditer(joined)}
    for s in owns:
        if s.name in stopped:
            continue
        for m in _EDIT_RE.finditer(joined):
            path = m.group("path")
            if path not in s.configs or s.rewrites(path) is not True:
                continue
            owner, mode = s.config_stat.get(path, ("", ""))
            out.append({"command": m.group(0).strip()[:200], "why": (
                f"{path} is written by {s.name} itself (measured: owner {owner}, mode "
                f"{mode}, service runs as {s.user}), and it rewrites the whole file when it stops. "
                f"An edit made while it runs is replaced the moment the service restarts -- live, that run "
                f"reported success and changed nothing. Stop it first: `systemctl stop {s.name}`, wait for "
                f"the process to go, edit, then start it, and read the value back AFTER the restart.")})
            break
    return out


#: the apps a step's own words name, so a service that holds no port is measured too
_NAME_RE = re.compile(r"\b(radarr|sonarr|prowlarr|lidarr|readarr|bazarr|jellyfin|plex|emby|qbittorrent(?:-nox)?|"
                      r"transmission(?:-daemon)?|deluged?|sabnzbd|caddy|nginx|pihole|pihole-FTL|unbound|"
                      r"palworld|control-panel|jackett|overseerr|tautulli|flaresolverr|byparr)\b", re.I)   # §17.1590 — the proxies too


#: §17.1421 — spellings people use for a service, for MEASURING it. Kept out of `_NAME_RE` on purpose:
#: `step_classify`'s title fallback reads `_NAME_RE` too, and "Point the router's DNS at Pi-hole" (phone-app
#: work, §17.1253) must not turn hands-on because Pi-hole became a known name there.
_ALIAS_RE = re.compile(r"\b(pi-hole)\b", re.I)
_ALIASES = {"pi-hole": "pihole"}


#: §17.2049 — the marks of a CHANGE the engine records: a pull request (`PR #1226`, `PRs #1216–#1225`) or a sprint-log
#: section (`§17.2043`). A parenthetical that cites one describes what some code change carries, not what this step does.
_CHANGE_REF_RE = re.compile(r"\bPRs?\s*#\d+|§\s*\d+\.\d+")


def _change_notes_blanked(text: str) -> str:
    """§17.2049 — `text` with every balanced parenthetical that cites a change (`_CHANGE_REF_RE`) blanked to spaces (so
    offsets keep their order). Nested parentheses are matched as one span: the outermost span that cites a change goes
    whole. An unbalanced `(` is left alone -- prose is not code, and a stray bracket must not swallow the step."""
    chars, stack = list(text), []
    spans: list[tuple[int, int]] = []
    for i, c in enumerate(text):
        if c == "(":
            stack.append(i)
        elif c == ")" and stack:
            spans.append((stack.pop(), i))
    done: list[tuple[int, int]] = []
    for a, b in sorted(spans, key=lambda ab: ab[0] - ab[1]):            # outermost (longest) first
        if any(x <= a and b <= y for x, y in done):
            continue
        if _CHANGE_REF_RE.search(text, a, b):
            chars[a:b + 1] = " " * (b + 1 - a)
            done.append((a, b))
    return "".join(chars)


def names_in(node: Optional[dict]) -> list[str]:
    """The service names a step's text mentions, lower-cased and deduplicated, in order of appearance.

    §17.1421 — "Pi-hole" is how people (and ADD125) spell it; the service listens as `pihole-FTL`. The
    hyphenated spelling matched nothing, so the step's Pi-hole was never measured: no guest, no address,
    and the model wrote `192.168.50.130` (the guest ID) and then a `<PIHOLE_IP>`."""
    # §17.1590 — the step's whole text: the planner wrote c2792d4b T7's "(… FlareSolverr)" into prompt_template, so
    # neither proxy was measured and the handlers kept a dead address
    # §17.2049 — but a service the body only MENTIONS inside a note of what a change carries is not one it acts on.
    # Live (job 0fb4ea7f RD79/RD80, "Inside VM 110: redeploy the scaffold engine's services at … (main 0ede435d; it
    # carries … (PRs #1216–#1225: … Prowlarr-only arr endpoints refused, …) …)"): every redeploy swept the guests for
    # Prowlarr (`service_guests named=['prowlarr']`, ~25 s), read it in 110 and 102, and carried 10.5k chars of
    # Prowlarr evidence into a frame that only redeploys the engine. A parenthetical that cites a PR or a §-section is
    # that history; c2792d4b T7's "(e.g., Palworld, media, network, FlareSolverr)" cites none, so its list still counts
    # (§17.1590). The title is what the step IS (§17.1705) and is never blanked.
    title = str((node or {}).get("title") or "")
    body = " ".join(str((node or {}).get(k) or "") for k in ("description", "prompt_template"))
    text = title + " " + _change_notes_blanked(body)
    hits = [(m.start(), m.group(1).lower()) for m in _NAME_RE.finditer(text)]
    hits += [(m.start(), _ALIASES[m.group(1).lower()]) for m in _ALIAS_RE.finditer(text)]
    return list(dict.fromkeys(n for _, n in sorted(hits)))
