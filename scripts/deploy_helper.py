#!/usr/bin/env python3
"""§17.3000 — the pure-data half of `make deploy` and scripts/deploy_smoke.sh (the bash half drives docker).

Subcommands (all read files / stdin and print; none touch docker or the network):

  profiles MODEL --present SVC... --env-profiles CSV
      The compose profiles the stack is running: every profile named in COMPOSE_PROFILES, plus every profile of a
      service that has a container in this project (running OR stopped — a stopped open-webui is still the
      operator's front end and must come back on the new image). One per line, sorted.
  services MODEL --profiles P...
      The services those profiles enable, one TSV row each:
      name  container_name  image  build(0|1)  context  healthcheck(0|1)  health_url
      (context: relative to the repo, "-" without a build — bash `read` with IFS=tab collapses an empty field)
      (health_url: the in-container http://127.0.0.1:PORT/…health URL its healthcheck probes, "-" when none)
  cstate
      Read `docker inspect NAME` JSON from stdin; print "status health image started" (health "none" without a
      healthcheck; "missing missing - -" when there is no such container).
  ctxhash DIR
      A content hash of a build context: sha256 over (relative path, NUL, bytes) of every file, sorted; __pycache__
      and *.pyc are left out. Stamped on the image as a label at build time, compared on the next deploy.
  alembic-head VERSIONS_DIR
      The one head revision of the repo's alembic chain (exit 1 when there is not exactly one).
  ui-build FILE
      The UI_BUILD value in a prefs.js text (FILE, or - for stdin).
  image-tag IMAGE
      The tag of an image reference without a leading "v" (ghcr.io/x/y:v0.14.0@sha256:… → 0.14.0).
  jget KEY
      Read JSON from stdin, print KEY (a dotted KEY walks nested objects; empty when absent or not JSON).
  otlp-span
      A one-span OTLP/protobuf ExportTraceServiceRequest on stdout (project "deploy-smoke").

MODEL is `docker compose --profile '*' config --format json` saved to a file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import struct
import sys
import time
from pathlib import Path


def _load(model: str) -> dict:
    return json.loads(Path(model).read_text())


def active_profiles(model: dict, present: list[str], env_profiles: str) -> list[str]:
    out = {p.strip() for p in (env_profiles or "").split(",") if p.strip() and p.strip() != "*"}
    services = model.get("services") or {}
    for name in present:
        out.update((services.get(name) or {}).get("profiles") or [])
    return sorted(out)


_HEALTH_URL = re.compile(r"http://(?:127\.0\.0\.1|localhost):\d+/[A-Za-z0-9_/]*health[z]?")


def container_state(inspect_json: str) -> str:
    try:
        data = json.loads(inspect_json or "[]")
    except ValueError:
        data = []
    if not data:
        return "missing missing - -"
    c = data[0]
    st = c.get("State") or {}
    health = (st.get("Health") or {}).get("Status") or "none"
    image = (c.get("Config") or {}).get("Image") or "-"
    return f"{st.get('Status') or 'unknown'} {health} {image} {st.get('StartedAt') or '-'}"


def active_services(model: dict, profiles: list[str], repo: Path) -> list[tuple[str, str, str, int, str, int, str]]:
    want = set(profiles)
    rows = []
    for name, svc in sorted((model.get("services") or {}).items()):
        svc_profiles = svc.get("profiles") or []
        if svc_profiles and not want.intersection(svc_profiles):
            continue
        build = svc.get("build")
        ctx = "-"
        if build:
            raw = Path(build.get("context") or ".")
            raw = raw if raw.is_absolute() else (repo / raw)
            try:
                ctx = os.path.relpath(raw.resolve(), repo.resolve())
            except ValueError:
                ctx = str(raw)
        hc = svc.get("healthcheck") or {}
        has_hc = 1 if hc and not hc.get("disable") else 0
        test = hc.get("test") or []
        m = _HEALTH_URL.search(" ".join(test) if isinstance(test, list) else str(test))
        rows.append((name, svc.get("container_name") or name, svc.get("image") or "", 1 if build else 0, ctx, has_hc,
                     m.group(0) if m else "-"))
    return rows


def context_hash(directory: Path) -> str:
    h = hashlib.sha256()
    files = []
    for root, dirs, names in os.walk(directory):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for n in names:
            if n.endswith(".pyc"):
                continue
            files.append(Path(root) / n)
    for f in sorted(files, key=lambda p: p.relative_to(directory).as_posix()):
        rel = f.relative_to(directory).as_posix()
        h.update(rel.encode() + b"\0")
        h.update(f.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


_REV = re.compile(r'^revision\s*(?::\s*\w+\s*)?=\s*["\']([^"\']+)["\']', re.M)
_DOWN = re.compile(r'^down_revision\s*(?::[^=]+)?=\s*(.+)$', re.M)


def alembic_heads(versions: Path) -> list[str]:
    revs, downs = set(), set()
    for f in sorted(versions.glob("*.py")):
        text = f.read_text()
        m = _REV.search(text)
        if not m:
            continue
        revs.add(m.group(1))
        d = _DOWN.search(text)
        if d:
            downs.update(re.findall(r'["\']([^"\']+)["\']', d.group(1)))
    return sorted(revs - downs)


_UI = re.compile(r'UI_BUILD\s*=\s*["\']([^"\']+)["\']')


def ui_build(text: str) -> str:
    m = _UI.search(text)
    return m.group(1) if m else ""


def image_tag(image: str) -> str:
    ref = image.split("@", 1)[0]
    last = ref.rsplit("/", 1)[-1]
    if ":" not in last:
        return ""
    tag = last.rsplit(":", 1)[1]
    return tag[1:] if tag[:1] == "v" and tag[1:2].isdigit() else tag


# ── a minimal protobuf encoder: just enough for one OTLP span ────────────────

def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _len(field: int, payload: bytes) -> bytes:
    return _varint((field << 3) | 2) + _varint(len(payload)) + payload


def _fixed64(field: int, value: int) -> bytes:
    return _varint((field << 3) | 1) + struct.pack("<Q", value)


def _kv(key: str, value: str) -> bytes:
    return _len(1, key.encode()) + _len(2, _len(1, value.encode()))


def otlp_span() -> bytes:
    now = time.time_ns()
    span = (_len(1, os.urandom(16)) + _len(2, os.urandom(8)) + _len(5, b"deploy_smoke")
            + _varint((6 << 3) | 0) + _varint(1) + _fixed64(7, now - 1_000_000) + _fixed64(8, now))
    resource = _len(1, _kv("service.name", "deploy-smoke")) + _len(1, _kv("openinference.project.name", "deploy-smoke"))
    scope_spans = _len(1, _len(1, b"scaffold.deploy_smoke")) + _len(2, span)
    resource_spans = _len(1, resource) + _len(2, scope_spans)
    return _len(1, resource_spans)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="deploy_helper.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("profiles")
    p.add_argument("model")
    p.add_argument("--present", nargs="*", default=[])
    p.add_argument("--env-profiles", default="")
    s = sub.add_parser("services")
    s.add_argument("model")
    s.add_argument("--profiles", nargs="*", default=[])
    s.add_argument("--repo", default=".")
    c = sub.add_parser("ctxhash")
    c.add_argument("dir")
    a = sub.add_parser("alembic-head")
    a.add_argument("versions")
    u = sub.add_parser("ui-build")
    u.add_argument("file")
    t = sub.add_parser("image-tag")
    t.add_argument("image")
    j = sub.add_parser("jget")
    j.add_argument("key")
    sub.add_parser("otlp-span")
    sub.add_parser("cstate")
    args = ap.parse_args(argv)

    if args.cmd == "profiles":
        print("\n".join(active_profiles(_load(args.model), args.present, args.env_profiles)))
    elif args.cmd == "services":
        for row in active_services(_load(args.model), args.profiles, Path(args.repo)):
            print("\t".join(str(x) for x in row))
    elif args.cmd == "ctxhash":
        print(context_hash(Path(args.dir)))
    elif args.cmd == "alembic-head":
        heads = alembic_heads(Path(args.versions))
        if len(heads) != 1:
            print(" ".join(heads), file=sys.stderr)
            return 1
        print(heads[0])
    elif args.cmd == "ui-build":
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text()
        print(ui_build(text))
    elif args.cmd == "image-tag":
        print(image_tag(args.image))
    elif args.cmd == "jget":
        try:
            v = json.loads(sys.stdin.read())
            for part in args.key.split("."):  # §17.3060 — a dotted key walks nested objects (engine.commit)
                v = v.get(part, "")
        except (ValueError, AttributeError):
            v = ""
        print(v if isinstance(v, str) else json.dumps(v))
    elif args.cmd == "cstate":
        print(container_state(sys.stdin.read()))
    elif args.cmd == "otlp-span":
        sys.stdout.buffer.write(otlp_span())
    return 0


if __name__ == "__main__":
    sys.exit(main())
