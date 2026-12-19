#!/usr/bin/env python3
"""§17.3061 — what a tagged release ships, built from the repo's own files (run by .github/workflows/release.yml).

  release.py check   --tag vX.Y.Z               the tag names pyproject's version and CHANGELOG.md has its section
  release.py notes   --tag vX.Y.Z [--image REF]  the release notes: the CHANGELOG section (+ the image and how to verify)
  release.py compose --image REPO@sha256:D --tag vX.Y.Z --out FILE
                                                 docker-compose.yml rewritten for a host WITHOUT the source tree: the
                                                 engine services run the released image by digest, nothing is built
  release.py bundle  --compose FILE --tag vX.Y.Z --out DIR.tar.gz
                                                 the compose (as docker-compose.yml) + .env.example + every file the
                                                 kept services bind-mount, under scaffold-engine-<tag>/

Fails closed: an unknown version, a missing CHANGELOG section, a non-digest image, a kept service that would still
build, a dangling depends_on, or a bind source the bundle cannot carry all exit nonzero.
"""
from __future__ import annotations

import argparse
import io
import re
import sys
import tarfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
REPO_URL = "https://github.com/LocketKeyLLC/scaffold-engine"
#: the image every engine service (orchestrator, reranker, queue) runs from a source checkout
ENGINE_IMAGE_PREFIX = "scaffold-engine:"

#: services a release does not ship, with why. Each builds from a docker/<name>/ context (or only serves one that
#: does); they stay a source-checkout feature (`make deploy`). A NEW built service must be named here or released.
SOURCE_ONLY: dict[str, str] = {
    "scaffold-ngspice": "EDA simulation sidecar, built from docker/ngspice",
    "scaffold-verilator": "EDA simulation sidecar, built from docker/verilator (a long -j1 g++ build)",
    "scaffold-symbiyosys": "formal-verification sidecar, built from docker/symbiyosys",
    "scaffold-coderunner": "code-runner sandbox, built from docker/coderunner",
    "scaffold-rehearsal": "settings-rehearsal sandbox, built from docker/rehearsal",
    "scaffold-enginetest": "engine-test sandbox: the dev image + the test suite, built from the source tree",
    "scaffold-enginetest-db": "the engine-test sandbox's own database; nothing else uses it",
}

#: bind-mount sources the bundle does not carry because scripts/install.sh writes them on the host
SEEDED_BY_INSTALL: dict[str, str] = {
    "./searxng": "install.sh writes searxng/settings.yml with a fresh secret_key (as bootstrap.sh does)",
}

#: §17.3164 — what install.sh needs to share the engine on the home network (its "use it from your phone?" question):
#: the overlays, the setup, the firewall gate + its units, the name service and the access-list validator they share
NETWORK_KIT: tuple[str, ...] = (
    "docker-compose.lan.yml", "docker-compose.lan-ui.yml", "scripts/lan_setup.sh", "scripts/scaffold_lan_gate.sh",
    "scripts/scaffold_lan_name.sh", "scripts/scaffold-lan-gate.service", "scripts/scaffold-lan-gate-apply.service",
    "scripts/scaffold-lan-gate.path", "app/modules/lan_access.py",
)

_SEMVER = re.compile(r"v(\d+\.\d+\.\d+)(?:-[0-9A-Za-z.-]+)?")
_DIGEST_REF = re.compile(r"[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}")
_IGNORED_BUNDLE_PARTS = {"__pycache__", "valves.json"}


def _die(msg: str) -> None:
    print(f"release: {msg}", file=sys.stderr)
    raise SystemExit(1)


def tag_version(tag: str) -> str:
    """``v1.7.0`` / ``v1.7.0-rc.1`` → ``1.7.0``; anything else is refused."""
    m = _SEMVER.fullmatch(tag)
    if not m:
        _die(f"tag {tag!r} is not vMAJOR.MINOR.PATCH[-PRERELEASE]")
    return m.group(1)  # pyright: ignore[reportOptionalMemberAccess] — _die raised above


def pyproject_version(root: Path = ROOT) -> str:
    m = re.search(r'^version = "([^"]+)"$', (root / "pyproject.toml").read_text(), re.M)
    return m.group(1) if m else ""


def changelog_section(version: str, root: Path = ROOT) -> str:
    """The body of CHANGELOG.md's ``## [version]`` section (heading excluded), stripped; "" when absent."""
    text = (root / "CHANGELOG.md").read_text()
    m = re.search(rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def check(tag: str, root: Path = ROOT) -> str:
    version = tag_version(tag)
    have = pyproject_version(root)
    if have != version:
        _die(f"tag {tag} names {version} but pyproject.toml says {have or '?'} — bump the version (make check-version)")
    if not changelog_section(version, root):
        _die(f"CHANGELOG.md has no '## [{version}]' section (or it is empty) — write the release notes first")
    # §17.3153 — the security policy must name this release line as the supported one
    minor = ".".join(version.split(".")[:2])
    policy = root / "SECURITY.md"
    if policy.exists() and f"| v{minor}.x | ✅ |" not in policy.read_text(encoding="utf-8"):
        _die(f"SECURITY.md does not list v{minor}.x as the supported line — update its Supported versions table")
    return version


def notes(tag: str, image: str = "", root: Path = ROOT) -> str:
    version = check(tag, root)
    out = [changelog_section(version, root), ""]
    if image:
        repo = image.split("@", 1)[0]
        out += [
            "## Install",
            "",
            "```sh",
            f"curl -fsSL {REPO_URL}/releases/download/{tag}/install.sh -o install.sh",
            "less install.sh   # read it first",
            f"bash install.sh --version {tag}",
            "```",
            "",
            "## Image",
            "",
            f"`{image}`",
            "",
            "Verify the signature and the SBOM attestation (keyless, GitHub Actions OIDC):",
            "",
            "```sh",
            f"cosign verify {image} \\",
            f"  --certificate-identity-regexp '^{REPO_URL}/\\.github/workflows/release\\.yml@refs/tags/v' \\",
            "  --certificate-oidc-issuer https://token.actions.githubusercontent.com",
            f"cosign verify-attestation --type spdxjson {image} \\",
            f"  --certificate-identity-regexp '^{REPO_URL}/\\.github/workflows/release\\.yml@refs/tags/v' \\",
            "  --certificate-oidc-issuer https://token.actions.githubusercontent.com",
            "```",
            "",
            f"Release files are listed with their sha256 in `SHA256SUMS`. `docker-compose.release.yml` runs `{repo}` by "
            "digest; the EDA, code-runner, rehearsal and engine-test sandboxes are built from a source checkout "
            "(`make deploy`) and are not in it.",
        ]
    return "\n".join(out).rstrip() + "\n"


def _bind_source(vol: object) -> str | None:
    """The host side of a short-syntax bind mount (``./x:/y[:ro]``, ``${V:-./x}:/y``); None for a named volume."""
    if not isinstance(vol, str):
        src = vol.get("source") if isinstance(vol, dict) and vol.get("type") == "bind" else None
        return str(src) if src else None
    src = vol.split(":/", 1)[0] if ":/" in vol else vol
    m = re.fullmatch(r"\$\{[A-Z0-9_]+:-([^}]*)\}", src)
    if m:
        src = m.group(1)
    return src if src.startswith(("./", "../", "/")) else None


def release_compose(image: str, tag: str, compose: dict) -> dict:
    """``compose`` (docker-compose.yml, parsed) rewritten for a released image. Raises SystemExit on a defect."""
    if not _DIGEST_REF.fullmatch(image):
        _die(f"image {image!r} is not REPO@sha256:<64 hex> — a release references its image by digest")
    services = compose.get("services") or {}
    kept: dict = {}
    for name, svc in services.items():
        if name in SOURCE_ONLY:
            continue
        svc = dict(svc)
        if str(svc.get("image", "")).startswith(ENGINE_IMAGE_PREFIX):
            svc["image"] = image
            svc.pop("build", None)
        if "build" in svc:
            _die(f"service {name} builds from source — release it as an image or add it to SOURCE_ONLY with why")
        kept[name] = svc
    for svc in kept.values():
        dep = svc.get("depends_on")
        if isinstance(dep, dict):
            svc["depends_on"] = {k: v for k, v in dep.items() if k in kept}
        elif isinstance(dep, list):
            svc["depends_on"] = [k for k in dep if k in kept]
        if dep is not None and not svc["depends_on"]:
            del svc["depends_on"]
    used_networks: set[str] = set()
    for svc in kept.values():
        nets = svc.get("networks") or []
        used_networks.update(nets if isinstance(nets, list) else list(nets))
    out = {k: v for k, v in compose.items() if k != "services"}
    out["services"] = kept
    if isinstance(out.get("networks"), dict):
        out["networks"] = {k: v for k, v in out["networks"].items() if k in used_networks}
    return out


def bind_sources(compose: dict) -> list[str]:
    seen: list[str] = []
    for svc in (compose.get("services") or {}).values():
        for vol in svc.get("volumes") or []:
            src = _bind_source(vol)
            if src and src not in seen:
                seen.append(src)
    return seen


def bundle_files(compose: dict, root: Path = ROOT) -> list[Path]:
    """Every repo file the kept services bind-mount (a directory contributes its files), plus .env.example."""
    files: list[Path] = [root / ".env.example"]
    for src in bind_sources(compose):
        norm = src.rstrip("/")
        if norm in SEEDED_BY_INSTALL:
            continue
        if not norm.startswith("./"):
            _die(f"bind source {src} is outside the project directory — a release cannot carry it")
        path = (root / norm[2:]).resolve()
        if root.resolve() not in path.parents:
            _die(f"bind source {src} escapes the repository")
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files += sorted(p for p in path.rglob("*")
                            if p.is_file() and not (_IGNORED_BUNDLE_PARTS & set(p.relative_to(root).parts)))
        else:
            _die(f"bind source {src} is not in the repository and install.sh does not seed it")
    uniq: list[Path] = []
    for f in files:
        if f not in uniq:
            uniq.append(f)
    return uniq


def compose_text(image: str, tag: str, root: Path = ROOT) -> str:
    compose = yaml.safe_load((root / "docker-compose.yml").read_text())
    rel = release_compose(image, tag, compose)
    head = (f"# scaffold-engine {tag} — generated by scripts/release.py from docker-compose.yml at that tag.\n"
            f"# The engine runs {image} (by digest; verify it with cosign, see the release notes).\n"
            "# Not shipped (built from a source checkout with `make deploy`): " + ", ".join(sorted(SOURCE_ONLY)) + ".\n"
            "# Install with install.sh from the same release; it writes .env next to this file and never sources it.\n")
    return head + yaml.safe_dump(rel, sort_keys=False, width=1000, default_flow_style=False)


def write_bundle(compose_file: Path, tag: str, out: Path, root: Path = ROOT) -> list[str]:
    compose = yaml.safe_load(compose_file.read_text())
    prefix = f"scaffold-engine-{tag}"
    names: list[str] = []

    def _add(tf: tarfile.TarFile, arcname: str, data: bytes, mode: int = 0o644) -> None:
        info = tarfile.TarInfo(f"{prefix}/{arcname}")
        info.size, info.mode, info.mtime = len(data), mode, 0
        info.uname = info.gname = "root"
        tf.addfile(info, io.BytesIO(data))
        names.append(arcname)

    with tarfile.open(out, "w:gz") as tf:
        _add(tf, "docker-compose.yml", compose_file.read_bytes())
        for f in bundle_files(compose, root):
            _add(tf, str(f.relative_to(root.resolve() if f.is_absolute() else root)), f.read_bytes())
        for rel in NETWORK_KIT:
            if rel not in names:
                _add(tf, rel, (root / rel).read_bytes(), 0o755 if rel.endswith(".sh") else 0o644)
    return names


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("check", "notes", "compose", "bundle"):
        p = sub.add_parser(name)
        p.add_argument("--tag", required=True)
        if name in ("notes", "compose"):
            p.add_argument("--image", required=(name == "compose"), default="")
        if name in ("compose", "bundle"):
            p.add_argument("--out", required=True, type=Path)
        if name == "bundle":
            p.add_argument("--compose", required=True, type=Path)
    a = ap.parse_args(argv)
    if a.cmd == "check":
        print(check(a.tag))
    elif a.cmd == "notes":
        sys.stdout.write(notes(a.tag, a.image))
    elif a.cmd == "compose":
        tag_version(a.tag)
        a.out.write_text(compose_text(a.image, a.tag))
        print(a.out)
    elif a.cmd == "bundle":
        tag_version(a.tag)
        for n in write_bundle(a.compose, a.tag, a.out):
            print(n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
