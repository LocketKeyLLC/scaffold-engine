r"""§17.2892 — the engine's own FlareSolverr/Byparr containers are placed from what the engine READS, never from the
2026-10-12 measurement (review 2026-12-12, runs2-10: ids 107/108, addresses .26/.27 and the proxy's `FS_URL` were
literals in the builder). The id comes from the pause's guest list (the guest already named for it, else the lowest
free id -- `pvesh get /cluster/nextid`'s rule); the address from the ledger. A slot it cannot read is refused.

Every address below is made up."""
from __future__ import annotations

import inspect

from app.modules import supervised_runs as sr

FS = {"title": "Deploy FlareSolverr"}
BP = {"title": "Deploy Byparr as its own LXC"}
ADD = {"title": "Add general TV indexers"}
PROWLARR = [type("S", (), {"name": "prowlarr", "guest": "102", "ports": ("9696",)})()]


def _inv(**names):
    ids = {k.lstrip("_"): v for k, v in names.items()}
    return {"cts": {g: "running" for g in ids}, "vms": {"100": "running"}, "names": {"100": "game-vm", **ids}}


def test_an_existing_engine_container_is_found_by_its_hostname():
    inv = _inv(_101="jellyfin", _233="byparr")
    env = {"substitutions": {"BYPARR_IP": "10.20.30.41"}}
    assert sr.engine_lxc_slot("byparr", inv, env) == ("233", "10.20.30.41", "")
    # and the address the engine holds for THAT guest counts, the same as the binding
    assert sr.engine_lxc_slot("byparr", {**inv, "addresses": {"233": ["10.20.30.41"]}}, {}) == ("233", "10.20.30.41", "")


def test_a_new_container_takes_the_lowest_free_id():
    inv = _inv(_101="jellyfin", _102="prowlarr", _104="sonarr")
    env = {"substitutions": {"FLARESOLVERR_IP": "10.20.30.42"}}
    assert sr.engine_lxc_slot("flaresolverr", inv, env) == ("103", "10.20.30.42", "")


def test_a_slot_it_cannot_read_is_refused_not_guessed():
    env = {"substitutions": {"BYPARR_IP": "10.20.30.41"}}
    cases = {
        "no listing": (None, env),
        "a family unread": ({**_inv(_101="jellyfin"), "unread": ["vms"]}, env),
        "no address held": (_inv(_101="jellyfin"), {}),
        "two named byparr": (_inv(_101="byparr", _102="byparr"), env),
        "two addresses": ({**_inv(_105="byparr"), "addresses": {"105": ["10.20.30.43"]}}, env),
    }
    for label, (inv, e) in cases.items():
        vmid, ip, why = sr.engine_lxc_slot("byparr", inv, e)
        assert (vmid, ip) == ("", "") and why, label
    # existing_only: no container named byparr is not a reason to invent one
    assert sr.engine_lxc_slot("byparr", _inv(_101="jellyfin"), env, existing_only=True)[2]


def test_the_deploy_is_built_from_the_slot():
    inv = _inv(_101="jellyfin", _102="prowlarr")
    env = {"substitutions": {"FLARESOLVERR_IP": "10.20.30.42", "BYPARR_IP": "10.20.30.41"}}
    fs = sr.rewrite_deploy_flaresolverr(FS, ["x"], ["y"], None, inv, env)
    assert fs[2] and "pct create 103 " in fs[0][0] and "ip=10.20.30.42/24" in fs[0][0] and fs[1][0].startswith("pct exec 103 ")
    bp = sr.rewrite_deploy_byparr(BP, ["x"], ["y"], None, inv, env)
    assert bp[2] and "pct create 103 " in bp[0][0] and "--hostname byparr" in bp[0][0] and "ip=10.20.30.41/24" in bp[0][0]
    # docstrings may cite the incident; the builders' code carries no address literal
    for fn in (sr.engine_lxc_deploy, sr.flaresolverr_deploy, sr.byparr_deploy, sr._lxc_create_or_recover):
        assert "192.168." not in inspect.getsource(fn).split('"""')[-1]


def test_an_unplaced_deploy_leaves_the_draft_and_the_frame_is_refused():
    inv = _inv(_101="jellyfin")
    for node, rewrite in ((FS, sr.rewrite_deploy_flaresolverr), (BP, sr.rewrite_deploy_byparr)):
        out, verify, notes = rewrite(node, ["x"], ["y"], None, inv, {})
        assert (out, verify, notes) == (["x"], ["y"], [])
        refused = sr.an_engine_service_it_cannot_place(node, None, inv, {})
        assert len(refused) == 1 and sr.ENGINE_SERVICE_UNPLACED in refused[0]["why"] and "_IP`" in refused[0]["why"]
        assert sr.whose_gap(refused[0]["why"]) == "machine"
    # placed: nothing refused
    env = {"substitutions": {"FLARESOLVERR_IP": "10.20.30.42", "BYPARR_IP": "10.20.30.41"}}
    assert sr.an_engine_service_it_cannot_place(FS, None, inv, env) == []
    assert sr.an_engine_service_it_cannot_place({"title": "Restart Jellyfin"}, None, inv, {}) == []


def test_the_indexer_proxy_points_at_the_byparr_the_engine_reads():
    inv = _inv(_102="prowlarr", _233="byparr")
    env = {"substitutions": {"BYPARR_IP": "10.20.30.41"}}
    cmds, _v, notes = sr.rewrite_add_general_tv_indexers(ADD, ["x"], ["y"], PROWLARR, inv, env)
    assert notes and '"http://10.20.30.41:8191/"' in cmds[0] and "FS_URL=sys.argv[2]" in cmds[0]
    assert "CT 233" in notes[0]["why"]
    # no Byparr the engine can find: draft left alone, frame refused with what is missing
    bare = _inv(_102="prowlarr")
    assert sr.rewrite_add_general_tv_indexers(ADD, ["x"], ["y"], PROWLARR, bare, env) == (["x"], ["y"], [])
    r = sr.an_engine_service_it_cannot_place(ADD, PROWLARR, bare, env)
    assert len(r) == 1 and "`byparr`" in r[0]["why"]


def test_the_engine_deployed_services_are_read_too():
    inv = _inv(_233="byparr", _234="flaresolverr")
    env = {"substitutions": {"BYPARR_IP": "10.20.30.41"}}
    got = sr.engine_deployed_services(["byparr", "flaresolverr"], [], inv, env)
    assert [(s.name, s.guest, s.address) for s in got] == [("byparr", "233", "10.20.30.41")]   # no FS address held → none
    assert sr.engine_deployed_services(["byparr"], [], None, env) == []


def test_frame_run_applies_the_gate_and_passes_the_ledger_to_the_rewrites():
    src = inspect.getsource(sr.frame_run)
    assert "an_engine_service_it_cannot_place(node, services, inventory, env)" in src
    for fn in ("rewrite_add_general_tv_indexers", "rewrite_deploy_flaresolverr", "rewrite_deploy_byparr"):
        assert f"{fn}(node, cmds, verify, services, inventory, env)" in src, fn
    assert "the engine cannot place its own service container" in sr._SHAPE_REFUSALS
