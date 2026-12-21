"""Sprint X.8 — sync_api_key.sh strict propagation (§17.3232: 3 places; the pipelines' valves are never written).

Tests run the script against a sandboxed scratch dir (SCAFFOLD_REPO_ROOT
+ SCAFFOLD_BASHRC_PATH overrides), so the live repo + ~/.bashrc are
never touched.

Cases:
  - KEY arg: writes to .env (creates or replaces) + bashrc; NEVER the key into valves.json (§17.3232: a saved copy of
    the old or new master key is blanked with a backup, a different hand-typed key is kept)
  - No arg, .env has key: verifies + propagates to bashrc
  - No arg, .env missing: exits non-zero (unrecoverable)
  - Idempotent: re-run after a successful run produces 0 changes
  - Idempotent: existing-line replacement vs. append-with-marker semantics
    on bashrc are both honored
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from cryptography.fernet import InvalidToken

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "sync_api_key.sh"
PIPELINE_NAMES = (
    "scaffold_router",
    "execution_handler",
    "dag_viewer",
    "gt_browser",
    "prompt_inspector",
)


def _seed_repo(tmp_path: Path, *, env_key: str | None = None) -> Path:
    """Create a scratch repo with the same shape sync_api_key.sh expects."""
    repo = tmp_path / "scaffold"
    repo.mkdir()
    (repo / "pipelines").mkdir()
    for name in PIPELINE_NAMES:
        d = repo / "pipelines" / name
        d.mkdir()
        (d / "valves.json").write_text(json.dumps(
            {"api_key": "stale-old-key", "orchestrator_url": "x"},
        ) + "\n")
    if env_key is not None:
        (repo / ".env").write_text(f"SCAFFOLD_API_KEY={env_key}\n")
    return repo


def _run_script(repo: Path, bashrc: Path, *args, expect_rc: int = 0) -> str:
    """Invoke the script in a sandboxed env. Returns combined stdout/stderr."""
    proc = subprocess.run(
        ["bash", str(SCRIPT), *args],
        env={
            **os.environ,
            "SCAFFOLD_REPO_ROOT": str(repo),
            "SCAFFOLD_BASHRC_PATH": str(bashrc),
            # Force non-tty so colour escapes don't pollute assertions.
            "TERM": "dumb",
        },
        capture_output=True, text=True,
    )
    assert proc.returncode == expect_rc, (
        f"unexpected rc={proc.returncode}; stderr={proc.stderr!r}; "
        f"stdout={proc.stdout!r}"
    )
    return proc.stdout + proc.stderr


def _read_valves_keys(repo: Path) -> dict[str, str]:
    return {
        name: json.loads((repo / "pipelines" / name / "valves.json").read_text())["api_key"]
        for name in PIPELINE_NAMES
    }


@pytest.mark.smoke
class TestSyncApiKeyArg:
    """KEY supplied as positional arg: full strict sync everywhere."""

    def test_writes_to_env_creates_when_missing(self, tmp_path):
        repo = _seed_repo(tmp_path)  # no .env
        bashrc = tmp_path / ".bashrc"
        bashrc.write_text("# pre-existing\n")
        new_key = "sk-scaffold-abcdef1234567890abcdef1234567890"

        _run_script(repo, bashrc, new_key)

        env_text = (repo / ".env").read_text()
        assert f"SCAFFOLD_API_KEY={new_key}" in env_text

    def test_writes_to_env_replaces_existing_line(self, tmp_path):
        repo = _seed_repo(tmp_path, env_key="sk-scaffold-old-1234567890")
        bashrc = tmp_path / ".bashrc"
        bashrc.write_text("")
        new_key = "sk-scaffold-newkey1234567890abcdef12345678"

        _run_script(repo, bashrc, new_key)

        env_text = (repo / ".env").read_text()
        # Single line for the key — no duplicate.
        key_lines = [l for l in env_text.splitlines() if l.startswith("SCAFFOLD_API_KEY=")]
        assert len(key_lines) == 1
        assert key_lines[0] == f"SCAFFOLD_API_KEY={new_key}"

    def test_never_writes_the_key_into_valves_and_blanks_a_saved_master_key(self, tmp_path):
        """§17.3232 — the pipelines collect their own key: a rotation blanks every saved copy of the OLD or the NEW
        master key (backed up, 0600) and keeps a different key the operator typed by hand."""
        old_key = "sk-scaffold-old-1234567890"
        new_key = "sk-scaffold-syncedkey1234567890abcdef1234"
        repo = _seed_repo(tmp_path, env_key=old_key)
        saved = {"scaffold_router": old_key, "execution_handler": old_key, "dag_viewer": new_key,
                 "gt_browser": "hand-typed-service-key-made-up", "prompt_inspector": ""}
        for name, key in saved.items():
            (repo / "pipelines" / name / "valves.json").write_text(json.dumps({"api_key": key, "orchestrator_url": "x"}))
        bashrc = tmp_path / ".bashrc"
        bashrc.write_text("")

        out = _run_script(repo, bashrc, new_key)

        assert _read_valves_keys(repo) == {"scaffold_router": "", "execution_handler": "", "dag_viewer": "",
                                           "gt_browser": "hand-typed-service-key-made-up", "prompt_inspector": ""}
        assert json.loads((repo / "pipelines" / "scaffold_router" / "valves.json").read_text())["orchestrator_url"] == "x"
        backups = sorted((repo / ".backups" / "pipelines-valves").glob("*/*.valves.json"))
        assert sorted(b.name for b in backups) == ["dag_viewer.valves.json", "execution_handler.valves.json",
                                                   "scaffold_router.valves.json"]
        assert {oct(b.stat().st_mode & 0o777) for b in backups} == {"0o600"}
        assert old_key not in out and new_key not in out, "a key was printed"

    def test_appends_export_line_when_bashrc_lacks_it(self, tmp_path):
        repo = _seed_repo(tmp_path, env_key="sk-scaffold-old-1234567890")
        bashrc = tmp_path / ".bashrc"
        bashrc.write_text("# user's existing rc\nalias ll='ls -la'\n")
        new_key = "sk-scaffold-newkey9999999999999999999999"

        _run_script(repo, bashrc, new_key)

        text = bashrc.read_text()
        # Original lines preserved.
        assert "alias ll='ls -la'" in text
        # New export line + marker comment appended.
        assert "managed by sync_api_key.sh" in text
        assert f"export SCAFFOLD_API_KEY={new_key}" in text

    def test_replaces_existing_export_line_in_place(self, tmp_path):
        repo = _seed_repo(tmp_path, env_key="sk-scaffold-old-1234567890")
        bashrc = tmp_path / ".bashrc"
        bashrc.write_text(
            "export SCAFFOLD_API_KEY=sk-scaffold-stale1234567890\n"
            "alias gs='git status'\n"
        )
        new_key = "sk-scaffold-fresh1234567890abcdef12345678"

        _run_script(repo, bashrc, new_key)

        text = bashrc.read_text()
        assert f"export SCAFFOLD_API_KEY={new_key}" in text
        # The old key is gone.
        assert "sk-scaffold-stale" not in text
        # User's other lines preserved.
        assert "alias gs='git status'" in text
        # No duplicate marker comment (we only append the marker on first
        # touch; replacement keeps a single export line).
        assert text.count("export SCAFFOLD_API_KEY=") == 1


@pytest.mark.smoke
class TestSyncApiKeyVerifyMode:
    """No KEY arg: read from .env, propagate to other places."""

    def test_propagates_env_key_to_bashrc_and_never_to_valves(self, tmp_path):
        env_key = "sk-scaffold-fromenv1234567890abcdef1234"
        repo = _seed_repo(tmp_path, env_key=env_key)
        bashrc = tmp_path / ".bashrc"
        bashrc.write_text("")

        _run_script(repo, bashrc)

        keys = _read_valves_keys(repo)
        assert all(v == "stale-old-key" for v in keys.values()), keys   # not the master key: left alone
        assert f"export SCAFFOLD_API_KEY={env_key}" in bashrc.read_text()
        # .env unchanged — verify mode never rewrites the source.
        assert (repo / ".env").read_text().rstrip() == f"SCAFFOLD_API_KEY={env_key}"

    def test_no_arg_no_env_exits_nonzero(self, tmp_path):
        repo = _seed_repo(tmp_path)  # no .env
        bashrc = tmp_path / ".bashrc"
        bashrc.write_text("")

        out = _run_script(repo, bashrc, expect_rc=2)
        assert "no KEY arg" in out or "not set" in out

    def test_env_with_only_comment_treated_as_unset(self, tmp_path):
        repo = _seed_repo(tmp_path)
        (repo / ".env").write_text("# SCAFFOLD_API_KEY=commented-out\n")
        bashrc = tmp_path / ".bashrc"
        bashrc.write_text("")

        out = _run_script(repo, bashrc, expect_rc=2)
        assert "not set" in out


@pytest.mark.smoke
class TestSyncApiKeyIdempotent:
    """Re-running on an already-synced repo must produce 0 changes."""

    def test_second_run_reports_zero_changes(self, tmp_path):
        env_key = "sk-scaffold-idem1234567890abcdef12345678"
        repo = _seed_repo(tmp_path, env_key=env_key)
        bashrc = tmp_path / ".bashrc"
        bashrc.write_text("")

        # First run: stale valves get updated.
        _run_script(repo, bashrc)
        # Second run: everything's aligned now.
        out2 = _run_script(repo, bashrc)

        # Summary line shows 0 changes; only "already aligned" rows.
        assert "changed=0" in out2
        # No "Next steps" reminder when nothing changed.
        assert "Next steps" not in out2


class TestRotationKeepsTheEncryptionKey:
    """§17.2849 — the API key doubles as the Fernet derivation secret while SCAFFOLD_SECRET_KEY is unset, so a
    rotation made every stored provider key / runner secret / MCP header undecryptable. The old key is pinned as
    SCAFFOLD_SECRET_KEY first."""

    OLD = "sk-scaffold-0ldk3y0ldk3y0ldk3y"
    NEW = "sk-scaffold-n3wk3yn3wk3yn3wk3y"

    def test_rotation_pins_the_old_key_as_the_secret_key_without_printing_it(self, tmp_path):
        repo = _seed_repo(tmp_path, env_key=self.OLD)
        (repo / ".env").chmod(0o600)
        out = _run_script(repo, tmp_path / ".bashrc", self.NEW)
        env = (repo / ".env").read_text().splitlines()
        assert f"SCAFFOLD_API_KEY={self.NEW}" in env
        assert f"SCAFFOLD_SECRET_KEY={self.OLD}" in env
        assert self.OLD not in out
        assert ((repo / ".env").stat().st_mode & 0o777) == 0o600

    def test_an_existing_secret_key_is_never_touched(self, tmp_path):
        repo = _seed_repo(tmp_path, env_key=self.OLD)
        with (repo / ".env").open("a") as fh:
            fh.write("SCAFFOLD_SECRET_KEY=independent-secret\n")
        _run_script(repo, tmp_path / ".bashrc", self.NEW)
        env = (repo / ".env").read_text().splitlines()
        assert [ln for ln in env if ln.startswith("SCAFFOLD_SECRET_KEY=")] == ["SCAFFOLD_SECRET_KEY=independent-secret"]

    @pytest.mark.parametrize("args", [(), ("sk-scaffold-0ldk3y0ldk3y0ldk3y",)], ids=["verify-mode", "same-key"])
    def test_no_rotation_no_pin(self, tmp_path, args):
        repo = _seed_repo(tmp_path, env_key=self.OLD)
        _run_script(repo, tmp_path / ".bashrc", *args)
        assert "SCAFFOLD_SECRET_KEY" not in (repo / ".env").read_text()

    def test_the_pinned_secret_still_decrypts_what_the_old_key_encrypted(self, monkeypatch):
        """The point of the pin, end to end through the real Fernet derivation (container lane)."""
        secrets = pytest.importorskip("app.utils.secrets")
        from pydantic import SecretStr

        from app.config import settings

        monkeypatch.setattr(secrets, "_cached", None)
        monkeypatch.setattr(settings, "scaffold_api_key", SecretStr(self.OLD))
        monkeypatch.setattr(settings, "scaffold_secret_key", SecretStr(""))
        token = secrets._fernet().encrypt(b"provider-key")
        monkeypatch.setattr(settings, "scaffold_api_key", SecretStr(self.NEW))
        monkeypatch.setattr(settings, "scaffold_secret_key", SecretStr(self.OLD))   # what the pin writes
        assert secrets._fernet().decrypt(token) == b"provider-key"
        monkeypatch.setattr(settings, "scaffold_secret_key", SecretStr(""))         # what rotation did
        with pytest.raises(InvalidToken):
            secrets._fernet().decrypt(token)

    def test_bootstrap_generates_an_independent_secret_key(self):
        src = (SCRIPT.parent / "bootstrap.sh").read_text()
        assert 'GEN_SECRET_KEY="$(openssl rand -hex 32)"' in src and "SCAFFOLD_SECRET_KEY=$GEN_SECRET_KEY" in src

    def test_compose_passes_the_secret_key_to_the_orchestrator(self):
        compose = SCRIPT.parent.parent / "docker-compose.yml"
        if not compose.exists():
            pytest.skip("host-only: docker-compose.yml not mounted")
        assert 'SCAFFOLD_SECRET_KEY: "${SCAFFOLD_SECRET_KEY:-}"' in compose.read_text()
