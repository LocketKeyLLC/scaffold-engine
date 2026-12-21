"""§17.2364 / §17.2365 — which guest a capability acts on is the step's OWN word, title first (review 2026-12-12,
runs2-5 / runs2-6).

§17.2364: `_named_guest` returned on ANY mention of a known app before it looked at "container N", so
"Disable IPv6 on container 104 (sonarr)" whose description mentions Jellyfin was rewritten into Jellyfin's guest.
§17.2365: the nameserver rewrite took its id from anywhere in the description and rebooted that container; it now
takes the title's id (or the guest of the app the title names), leaves the draft when the description names a
different one, and reads the gateway off the host's default route instead of a literal.
"""
from __future__ import annotations

import shlex
import subprocess

from app.modules import service_truth as st
from app.modules import supervised_runs as sr

SERVICES = [st.ServiceTruth(guest="101", unit="jellyfin.service", name="jellyfin", ports=("8096",)),
            st.ServiceTruth(guest="104", unit="sonarr.service", name="sonarr", ports=("8989",))]
INV = {"cts": {"101": "running", "104": "running", "111": "running"},
       "names": {"101": "jellyfin", "104": "sonarr", "111": "control-panel"}}


def test_an_explicit_id_in_the_title_beats_an_app_the_description_mentions():
    node = {"title": "Disable IPv6 on container 104",
            "description": "Jellyfin's metadata fetches hang on the dead IPv6 route the same way."}
    assert sr.step_guest(node, SERVICES, INV)[1] == "104"
    node2 = {"title": "Disable IPv6 in jellyfin", "description": "the same as container 104 had"}
    assert sr.step_guest(node2, SERVICES, INV)[1] == "101"


def test_an_id_and_an_app_that_disagree_name_nothing():
    assert sr.step_guest({"title": "Disable IPv6 on container 104 (jellyfin)"}, SERVICES, INV) == ("", "", "")
    assert sr.step_guest({"title": "Disable IPv6 on container 104 (sonarr)"}, SERVICES, INV)[1] == "104"


def test_the_disable_ipv6_rewrite_targets_the_titles_guest():
    node = {"title": "Disable IPv6 on container 104", "description": "jellyfin had the same dead route"}
    cmds, _v, notes = sr.rewrite_disable_ipv6_in_guest(node, ["x"], ["y"], SERVICES, INV)
    assert notes and cmds[0].startswith("pct exec 104 -- ")


def test_the_nameserver_id_is_the_titles_and_a_different_one_in_the_body_leaves_the_draft():
    ok = {"title": "Give container 107 a working nameserver", "prompt_template": "apt cannot resolve names."}
    assert "pct set 107 " in sr.rewrite_set_container_nameserver(ok, ["x"], ["y"])[0][0]
    by_app = {"title": "Give sonarr a working nameserver", "prompt_template": "it cannot resolve"}
    assert "pct set 104 " in sr.rewrite_set_container_nameserver(by_app, ["x"], ["y"], SERVICES, INV)[0][0]
    mixed = {"title": "Fix the resolver for the media stack",
             "prompt_template": "From CT 111 run `ssh …`; the nameserver is broken."}
    assert sr.rewrite_set_container_nameserver(mixed, ["x"], ["y"], SERVICES, INV) == (["x"], ["y"], [])
    other = {"title": "Give container 107 a working nameserver", "prompt_template": "copy CT 111's resolver."}
    assert sr.rewrite_set_container_nameserver(other, ["x"], ["y"]) == (["x"], ["y"], [])


def test_the_gateway_is_read_off_the_hosts_default_route(tmp_path):
    cmd = sr.rewrite_set_container_nameserver({"title": "Give container 107 a working nameserver"}, ["x"], ["y"])[0][0]
    assert "192.168.50.1" not in cmd
    script = shlex.split(cmd)[2]
    gw_line = script.split("; ")[0]
    # a stand-in `ip` that prints the two route shapes the host has had (§17.2174)
    for route in ("default via 10.9.8.1 dev vmbr0 proto kernel onlink",
                  "default nhid 12 via 10.9.8.1 dev vmbr0 proto static"):
        (tmp_path / "ip").write_text(f"#!/bin/sh\necho '{route}'\n")
        (tmp_path / "ip").chmod(0o755)
        out = subprocess.run(["sh", "-c", gw_line + '; echo "$gw"'], capture_output=True, text=True,
                             env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, timeout=10).stdout.strip()
        assert out == "10.9.8.1", (route, out)
