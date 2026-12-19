"""§17.3169 — the pieces of "use the engine from your phone" are wired where a person meets them.

Static checks over the shipped files (the behaviour of each script is proven at bash level in
test_the_lan_gate_names_no_address_17_3160.py, test_the_lan_name_follows_the_address_17_3163.py,
test_lan_setup_is_one_password_17_3164.py and test_deploy_and_smoke_17_3000.py).
"""
from __future__ import annotations

import pathlib
import re
import sys

import yaml

ROOT = pathlib.Path(__file__).parents[1]


def _yaml(name: str) -> dict:
    class _Loader(yaml.SafeLoader):
        pass
    # compose's merge tags (!override / !reset) are not YAML core: read them as plain values
    _Loader.add_constructor("!override", lambda loader, node: loader.construct_sequence(node)
                            if isinstance(node, yaml.SequenceNode) else loader.construct_mapping(node))
    return yaml.load((ROOT / name).read_text(), Loader=_Loader)  # noqa: S506 — a SafeLoader subclass


def test_the_overlays_bind_no_host_address_and_require_none():
    text = (ROOT / "docker-compose.lan.yml").read_text() + (ROOT / "docker-compose.lan-ui.yml").read_text()
    assert ":?" not in text.split("services:", 1)[1]               # nothing in .env is required any more
    assert "${SCAFFOLD_LAN_ADDRESS" not in text                      # a stale address cannot break the bind
    orch = _yaml("docker-compose.lan.yml")["services"]["scaffold-orchestrator"]
    assert orch["ports"] == ["${SCAFFOLD_LAN_BIND:-0.0.0.0}:8000:8000"]
    assert "ports: !override" in (ROOT / "docker-compose.lan.yml").read_text()   # replaces 127.0.0.1:8000, not added
    env = orch["environment"]
    assert env["SCAFFOLD_LAN_URL"] == "${SCAFFOLD_LAN_URL:-http://${SCAFFOLD_LAN_NAME:-scaffold.local}:8000}"
    assert env["SCAFFOLD_LAN_STATE_DIR"] == "/var/lib/scaffold-lan"
    assert orch["volumes"] == ["${SCAFFOLD_LAN_STATE_DIR:-~/.cache/scaffold-ops/lan}:/var/lib/scaffold-lan"]
    ntfy = _yaml("docker-compose.lan.yml")["services"]["scaffold-ntfy"]["environment"]
    assert ntfy["NTFY_BASE_URL"] == "${NTFY_BASE_URL:-http://${SCAFFOLD_LAN_NAME:-scaffold.local}:${NTFY_PORT:-8095}}"
    ui = _yaml("docker-compose.lan-ui.yml")["services"]["open-webui"]
    assert ui["ports"] == ["${SCAFFOLD_LAN_BIND:-0.0.0.0}:3000:8080"]
    base = (ROOT / "docker-compose.yml").read_text()
    assert '- "127.0.0.1:8000:8000"' in base and "SCAFFOLD_LAN" not in base     # off by default


def test_doctor_bootstrap_and_deploy_check_the_home_network():
    doctor = (ROOT / "scripts/doctor.sh").read_text()
    assert 'bash "$REPO_ROOT/scripts/scaffold_lan_name.sh" check' in doctor
    assert 'bash "$REPO_ROOT/scripts/lan_setup.sh" needs-switch' in doctor
    assert "15. Home network" in doctor
    assert 'bash "$REPO_ROOT/scripts/lan_setup.sh" needs-switch' in (ROOT / "scripts/bootstrap-host.sh").read_text()
    deploy = (ROOT / "scripts/deploy.sh").read_text()
    assert 'bash "$REPO/scripts/lan_setup.sh" needs-switch' in deploy
    assert deploy.index("needs-switch") < deploy.index('dl_compose "${P[@]}" up -d --no-build\n')
    assert 'bash "$REPO/scripts/scaffold_lan_name.sh" check' in (ROOT / "scripts/deploy_smoke.sh").read_text()


def test_the_make_targets_need_no_sudo_but_the_one_explained_step():
    mk = (ROOT / "Makefile").read_text()
    for target, cmd in (("network-on", "lan_setup.sh on"), ("network-off", "lan_setup.sh off"),
                        ("network-status", "lan_setup.sh status"), ("network-uninstall", "lan_setup.sh uninstall"),
                        ("lan-name-install", "scaffold_lan_name.sh install"),
                        ("lan-name-uninstall", "scaffold_lan_name.sh uninstall")):
        m = re.search(rf"^{re.escape(target)}:.*\n\t@bash scripts/{re.escape(cmd)}$", mk, re.M)
        assert m, target
    # the ONE place a password is asked for: lan_setup.sh's root step, after the explanation
    setup = (ROOT / "scripts/lan_setup.sh").read_text()
    assert setup.count('$SUDO "${cmd[@]}"') == 1
    assert setup.index("explain_password\n") < setup.index("root_step root-install")
    for f in ("scaffold_lan_gate.sh", "scaffold_lan_name.sh"):
        assert not re.search(r"\bsudo\b", (ROOT / "scripts" / f).read_text().split("\nset -", 1)[1]), f


def test_a_guest_deploy_turns_the_overlay_on_from_its_allow_list():
    src = (ROOT / "scripts/deploy_on_guest.sh").read_text()
    assert 'if [ -n "$(get SCAFFOLD_LAN_ALLOW)$(get SCAFFOLD_LAN_ADDRESS)" ]; then files="$files:docker-compose.lan.yml"' in src


def test_the_release_carries_the_network_kit():
    sys.path.insert(0, str(ROOT / "scripts"))
    import release
    for rel in release.NETWORK_KIT:
        assert (ROOT / rel).is_file(), rel
    units = {p.name for p in (ROOT / "scripts").glob("scaffold-lan-gate*")}
    assert units <= {pathlib.Path(r).name for r in release.NETWORK_KIT}


def test_the_engine_ships_the_path_unit_among_its_own():
    from app.modules import supervised_runs as sr
    sr.engine_shipped_units.cache_clear()
    assert {"scaffold-lan-gate", "scaffold-lan-gate-apply"} <= sr.engine_shipped_units()
