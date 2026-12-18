"""§17.3061 — a tag publishes a signed, SBOM-attested release whose compose runs the image by digest.

Host-only (runs in `make ci-tier-0`). The workflow cannot run here (it needs a tag push, ghcr and GitHub OIDC), so
this reads .github/workflows/release.yml as data: its trigger, its token, the order of its steps, and every `run:`
body through `bash -n`. scripts/release.py — the part that decides what ships — runs for real on the repo's own
docker-compose.yml, pyproject.toml and CHANGELOG.md.
"""
from __future__ import annotations

import copy
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WF = ROOT / ".github" / "workflows" / "release.yml"
BASH = shutil.which("bash") or "/bin/bash"
pytestmark = pytest.mark.skipif(not WF.exists() or not (ROOT / "CHANGELOG.md").exists() or not (ROOT / "milvus-config").is_dir(),
                                reason="host-only static gate — runs in `make ci-tier-0`")

sys.path.insert(0, str(ROOT / "scripts"))
import release  # noqa: E402

DIGEST_IMAGE = "ghcr.io/locketkeyllc/scaffold-engine@sha256:" + "ab" * 32


def _wf() -> dict:
    return yaml.safe_load(WF.read_text())


def _steps() -> list[dict]:
    return _wf()["jobs"]["release"]["steps"]


def _index(pred) -> int:
    for i, s in enumerate(_steps()):
        if pred(s):
            return i
    raise AssertionError("step not found")


def _uses(prefix: str):
    return lambda s: str(s.get("uses", "")).startswith(prefix)


def _runs(word: str):
    return lambda s: word in str(s.get("run", ""))


# ── the workflow ─────────────────────────────────────────────────────────────

def test_only_a_version_tag_triggers_it():
    doc = _wf()
    on = doc.get("on", doc.get(True))  # PyYAML reads a bare `on:` key as True
    assert on == {"push": {"tags": ["v*"]}}


def test_the_token_is_read_only_except_for_the_three_grants_the_release_needs():
    doc = _wf()
    assert doc["permissions"] == {"contents": "read"}
    assert list(doc["jobs"]) == ["release"]
    assert doc["jobs"]["release"]["permissions"] == {"contents": "write", "packages": "write", "id-token": "write"}
    assert doc["jobs"]["release"]["runs-on"] == "ubuntu-latest"  # never the self-hosted runner


def test_every_run_body_parses_under_bash_and_takes_no_expression_inline():
    """`${{ … }}` pasted into a script is a code-injection path (a tag name is attacker-chosen text); values arrive
    through `env:` instead."""
    for step in _steps():
        body = step.get("run")
        if not body:
            continue
        assert "${{" not in body, f"{step.get('name')}: pass expressions through env:, not inline"
        r = subprocess.run([BASH, "-n"], input=body, capture_output=True, text=True)  # noqa: S603
        assert r.returncode == 0, (step.get("name"), r.stderr)


def test_the_steps_run_in_the_order_a_release_needs():
    check = _index(_runs("release.py check"))
    build = _index(_uses("docker/build-push-action@"))
    pin = _index(_runs("sha256:[0-9a-f]{64}"))
    sbom = _index(_uses("anchore/sbom-action@"))
    sign = _index(_runs("cosign sign --yes"))
    verify = _index(_runs("cosign verify "))
    bundle = _index(_runs("release.py compose"))
    sums = _index(_runs("sha256sum"))
    publish = _index(_runs("gh release create"))
    assert check < build < pin < sbom < sign < verify < bundle < sums < publish
    assert publish == len(_steps()) - 1


def test_the_image_is_amd64_with_the_tag_and_commit_baked_in_and_used_by_digest():
    build = _steps()[_index(_uses("docker/build-push-action@"))]["with"]
    assert build["platforms"] == "linux/amd64" and build["target"] == "runtime" and build["push"] is True
    args = build["build-args"].splitlines()
    assert "ENGINE_COMMIT=${{ github.sha }}" in args and "ENGINE_VERSION=${{ github.ref_name }}" in args
    # everything after the build reads the pinned digest, never the mutable tag
    steps = _steps()
    for step in steps[_index(_runs("sha256:[0-9a-f]{64}")) + 1:]:
        text = yaml.safe_dump(step)
        if "IMAGE" in text or "image:" in text:
            assert "steps.pin.outputs.image" in text, step.get("name")


def test_the_sbom_is_signed_and_attested_and_the_users_verify_command_passes_in_ci():
    sign = _steps()[_index(_runs("cosign sign --yes"))]["run"]
    assert "cosign attest --yes --type spdxjson --predicate" in sign
    verify = _steps()[_index(_runs("cosign verify "))]
    identity = verify["env"]["IDENTITY"]
    assert identity == r"^https://github.com/${{ github.repository }}/\.github/workflows/release\.yml@refs/tags/v"
    assert "--certificate-oidc-issuer https://token.actions.githubusercontent.com" in verify["run"]
    assert "cosign verify-attestation --type spdxjson" in verify["run"]
    # the notes tell users the same identity for this repository
    notes = release.notes("v" + release.pyproject_version(), DIGEST_IMAGE)
    assert r"--certificate-identity-regexp '^https://github.com/LocketKeyLLC/scaffold-engine/\.github/workflows/release\.yml@refs/tags/v'" in notes
    assert "--certificate-oidc-issuer https://token.actions.githubusercontent.com" in notes


def test_the_release_attaches_compose_bundle_installer_sboms_and_signed_checksums():
    steps = _steps()
    formats = sorted(s["with"]["format"] for s in steps if str(s.get("uses", "")).startswith("anchore/sbom-action@"))
    assert formats == ["cyclonedx-json", "spdx-json"]
    for s in steps:
        if str(s.get("uses", "")).startswith("anchore/sbom-action@"):
            assert s["with"]["output-file"].startswith("dist/")
    bundle = steps[_index(_runs("release.py compose"))]["run"]
    assert "--out dist/docker-compose.release.yml" in bundle and "cp scripts/install.sh dist/install.sh" in bundle
    sums = steps[_index(_runs("sha256sum"))]
    assert sums["working-directory"] == "dist" and "cosign sign-blob --yes --bundle SHA256SUMS.sigstore.json" in sums["run"]
    publish = steps[_index(_runs("gh release create"))]["run"]
    assert 'gh release create "$TAG" dist/* --verify-tag' in publish and "--notes-file" in publish


# ── scripts/release.py ───────────────────────────────────────────────────────

def _repo(tmp_path: Path, version: str, changelog: str) -> Path:
    (tmp_path / "pyproject.toml").write_text(f'[project]\nname = "x"\nversion = "{version}"\n')
    (tmp_path / "CHANGELOG.md").write_text(changelog)
    return tmp_path


_LOG = "# Changelog\n\n## [2.0.0] — 2027-01-01\n\nThe big one.\n\n### Added\n\n- a thing\n\n## [1.9.0] — 2026-12-01\n\nOld.\n"


def test_check_accepts_the_matching_tag_and_a_prerelease_of_it(tmp_path):
    root = _repo(tmp_path, "2.0.0", _LOG)
    assert release.check("v2.0.0", root) == "2.0.0"
    assert release.check("v2.0.0-rc.1", root) == "2.0.0"
    assert release.changelog_section("2.0.0", root) == "The big one.\n\n### Added\n\n- a thing"


@pytest.mark.parametrize("tag,version,log", [
    ("v2.0.1", "2.0.0", _LOG),                       # the tag is not the version
    ("v1.9.0", "2.0.0", _LOG),                       # an older section exists but pyproject moved on
    ("v2.0.0", "2.0.0", "# Changelog\n\n## [1.9.0]\n\nOld.\n"),   # no section for it
    ("v2.0.0", "2.0.0", "# Changelog\n\n## [2.0.0]\n\n## [1.9.0]\n\nOld.\n"),  # an empty section
    ("2.0.0", "2.0.0", _LOG),                        # not a v-tag
    ("v2.0", "2.0.0", _LOG),
    ("v2.0.0;rm -rf /", "2.0.0", _LOG),
])
def test_check_refuses_a_tag_the_repo_does_not_back(tmp_path, tag, version, log):
    root = _repo(tmp_path, version, log)
    with pytest.raises(SystemExit) as e:
        release.check(tag, root)
    assert e.value.code == 1


def test_check_refuses_a_release_the_security_policy_does_not_support(tmp_path):
    # §17.3153 — v1.8.0's tag push was blocked because SECURITY.md still named v1.6.x; the check now says so first
    root = _repo(tmp_path, "2.0.0", _LOG)
    (root / "SECURITY.md").write_text("| main | ✅ |\n| v1.9.x | ✅ |\n| < v1.9 | ❌ |\n")
    with pytest.raises(SystemExit) as e:
        release.check("v2.0.0", root)
    assert e.value.code == 1
    (root / "SECURITY.md").write_text("| main | ✅ |\n| v2.0.x | ✅ |\n| < v2.0 | ❌ |\n")
    assert release.check("v2.0.0", root) == "2.0.0"


def test_the_repo_itself_can_be_released_at_its_current_version():
    v = release.pyproject_version()
    assert release.check(f"v{v}") == v


def _compose() -> dict:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text())


def test_the_release_compose_runs_the_engine_by_digest_and_builds_nothing():
    rel = release.release_compose(DIGEST_IMAGE, "v1.0.0", _compose())
    svcs = rel["services"]
    assert {"scaffold-orchestrator", "scaffold-postgres", "milvus-standalone", "scaffold-redis", "searxng"} <= set(svcs)
    for name, svc in svcs.items():
        assert "build" not in svc, name
        image = str(svc["image"])
        assert "@sha256:" in image, f"{name}: {image} is not pinned by digest"
        assert not image.startswith(release.ENGINE_IMAGE_PREFIX), name
    for name in ("scaffold-orchestrator", "reranker", "queue"):
        assert svcs[name]["image"] == DIGEST_IMAGE
    assert not set(svcs) & set(release.SOURCE_ONLY)
    for name, svc in svcs.items():
        dep = svc.get("depends_on") or {}
        assert set(dep) <= set(svcs), f"{name} depends on a service the release does not ship"
    used = {n for s in svcs.values() for n in (s.get("networks") or [])}
    assert set(rel["networks"]) == used


def test_every_service_that_builds_is_released_as_the_image_or_named_source_only():
    for name, svc in _compose()["services"].items():
        if "build" in svc:
            assert str(svc["image"]).startswith(release.ENGINE_IMAGE_PREFIX) or name in release.SOURCE_ONLY, name
    assert set(release.SOURCE_ONLY) <= set(_compose()["services"]), "SOURCE_ONLY names a service compose dropped"


def test_a_new_built_sidecar_fails_the_release_until_it_is_decided():
    c = copy.deepcopy(_compose())
    c["services"]["scaffold-newthing"] = {"image": "scaffold-newthing:local", "build": {"context": "docker/newthing"}}
    with pytest.raises(SystemExit):
        release.release_compose(DIGEST_IMAGE, "v1.0.0", c)


@pytest.mark.parametrize("image", ["ghcr.io/locketkeyllc/scaffold-engine:v1.0.0",
                                   "ghcr.io/locketkeyllc/scaffold-engine@sha256:abc",
                                   "scaffold-engine:local", ""])
def test_a_release_compose_refuses_an_image_that_is_not_a_digest(image):
    with pytest.raises(SystemExit):
        release.release_compose(image, "v1.0.0", _compose())


def test_the_bundle_carries_every_file_the_kept_services_mount(tmp_path):
    out = tmp_path / "rel.yml"
    out.write_text(release.compose_text(DIGEST_IMAGE, "v1.0.0"))
    rel = yaml.safe_load(out.read_text())
    assert rel["services"]["scaffold-orchestrator"]["image"] == DIGEST_IMAGE
    tgz = tmp_path / "b.tar.gz"
    names = release.write_bundle(out, "v1.0.0", tgz)
    with tarfile.open(tgz) as tf:
        members = {m.name for m in tf.getmembers()}
    assert all(m.startswith("scaffold-engine-v1.0.0/") for m in members)
    assert {"docker-compose.yml", ".env.example", "db/init.sql", "milvus-config/user.yaml",
            "pipelines/scaffold_router.py"} <= set(names)
    assert not [n for n in names if n.endswith("valves.json") or "__pycache__" in n]
    for src in release.bind_sources(rel):
        norm = src.rstrip("/")
        if norm in release.SEEDED_BY_INSTALL:
            continue
        rel_path = norm[2:]
        assert rel_path in names or any(n.startswith(rel_path + "/") for n in names), src


def test_what_install_must_seed_is_seeded_by_install():
    install = (ROOT / "scripts" / "install.sh").read_text()
    assert release.SEEDED_BY_INSTALL == {"./searxng": release.SEEDED_BY_INSTALL["./searxng"]}
    assert re.search(r"searxng/settings\.yml", install)


def test_a_bind_source_the_bundle_cannot_carry_is_refused():
    c = {"services": {"x": {"image": "a@sha256:" + "0" * 64, "volumes": ["/etc/hostfile:/y:ro"]}}}
    with pytest.raises(SystemExit):
        release.bundle_files(c)
    c["services"]["x"]["volumes"] = ["./not-in-the-repo-anywhere:/y"]
    with pytest.raises(SystemExit):
        release.bundle_files(c)
    c["services"]["x"]["volumes"] = ["named-volume:/y", "${SEARXNG_CONFIG_DIR:-./searxng}:/etc/searxng:ro"]
    assert release.bundle_files(c) == [ROOT / ".env.example"]
