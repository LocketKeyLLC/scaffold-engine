"""§17.2209–2211 — split checks keep their subject; planned outputs become a done-when; the replay harness's math.

Live (laptop DB, 694 plan-time steps over 28 jobs): 31 pairs of steps in one plan shared a title, every one a split
check that had lost its subject ("Verify responses" x3, "Verify api" x5, "Verify they exist" x2 …).
"""
from __future__ import annotations

import importlib.util
import pathlib

from app.modules.dag_generator import (
    _split_check_name, outputs_as_done_when, planned_outputs_of, split_bundled_validation,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _harness():
    spec = importlib.util.spec_from_file_location("plan_replay", ROOT / "scripts" / "plan_replay.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _v(nid, name, notes, deps=("T1",)):
    return {"id": nid, "name": name, "type": "validation", "depends_on": list(deps), "notes": notes}


def test_five_endpoint_checks_split_into_ten_distinct_steps():
    """The live 5b71ec89 shape: five endpoint checks, each 'responses and correct JSON' -> 'Verify responses' x5."""
    subjects = ["Palworld endpoint", "Media endpoints", "Scaffold endpoints", "Network endpoint", "Overview endpoint"]
    plan = [{"id": "T1", "name": "Build", "type": "action", "depends_on": []}] + [
        _v(f"T{i + 2}", f"Verify {s}", "Check the endpoint responds with 200 and returns correct JSON.")
        for i, s in enumerate(subjects)]
    out = split_bundled_validation(plan)
    names = [t["name"] for t in out if t["type"] == "validation"]
    assert len(names) == 10 and len(set(names)) == 10, names
    # a bare clause takes the subject; a clause naming the same generic subject in every sibling does too
    assert "Verify Palworld endpoint: returns correct JSON" in names
    assert "Verify Overview endpoint: the endpoint responds with 200" in names
    notes = [t["notes"] for t in out if t["id"] == "T2"]
    assert notes == ["Verify: Palworld endpoint: the endpoint responds with 200. (split from T2: Verify Palworld endpoint)"]


def test_a_split_name_no_other_step_shares_keeps_its_own_words():
    plan = [{"id": "T1", "name": "Build", "type": "action", "depends_on": []},
            _v("T2", "Validate entire build", "Check all services reachable, firewall rules correct, VPN works."),
            {"id": "T3", "name": "Verify VPN works", "type": "action", "depends_on": ["T2"]}]
    names = [t["name"] for t in split_bundled_validation(plan)]
    # "Verify VPN works" collides with T3's own title -> stated about its subject; "entire build" names nothing,
    # so it stays as it was (and the collision is recorded honestly, not invented away)
    assert "Verify all services reachable" in names and "Verify firewall rules correct" in names
    assert names.count("Verify VPN works") == 2


def test_a_pronoun_or_bare_clause_takes_the_subject_and_a_clause_with_its_own_keeps_its_words():
    cases = [
        ("Verify Radarr root folders", "they exist", "Verify Radarr root folders: they exist"),
        ("Verify Sonarr root folders", "are writable", "Verify Sonarr root folders: are writable"),
        ("Verify download client wiring", "Radarr", "Verify download client wiring: Radarr"),
        ("Verify Radarr connectivity", "it can reach its download client qBittorrent",
         "Verify Radarr connectivity: it can reach its download client qBittorrent"),
        # its own subject: unchanged
        ("Validate entire build", "VPN works", "Verify VPN works"),
        ("Verify the panel", "the panel serves index.html", "Verify the panel serves index.html"),
        ("Verify point-in-time correctness", "that every signal has a publication_timestamp",
         "Verify that every signal has a publication_timestamp"),
        ("Verify Jellyfin library paths", "Shows points to the folder Sonarr imports into",
         "Verify Shows points to the folder Sonarr imports into"),
    ]
    got = [_split_check_name(orig, clause)[0] for orig, clause, _ in cases]
    assert got == [want for _, _, want in cases]


def test_a_long_name_is_cut_at_a_word():
    name, stated = _split_check_name("Verify Jellyfin connectivity", "the server answers at http://192.0.2.10:8096/System/Info/Public with JSON")
    assert len(name) <= 72 and not name.endswith("/") and stated.endswith("with JSON")


def test_outputs_become_the_done_when_only_where_the_notes_have_none():
    tasks = [
        {"id": "T1", "notes": "Pick the stack.", "outputs": ["chosen libraries and why."]},
        {"id": "T2", "notes": "Write it. Done when the tests pass.", "outputs": ["parser module"]},
        {"id": "T3", "notes": "Readme.", "outputs": []},
        {"id": "T4", "notes": "", "outputs": ["one LXC running", "", 7, "its IP set"]},
        {"id": "T5", "notes": "x", "outputs": "not a list"},
    ]
    assert outputs_as_done_when(tasks) == ["T1", "T4"]
    assert tasks[0]["notes"] == "Pick the stack.\n\nDone when: chosen libraries and why."
    assert tasks[1]["notes"] == "Write it. Done when the tests pass."
    assert tasks[3]["notes"] == "Done when: one LXC running; its IP set."
    assert [t["notes"] for t in tasks[2::2]] == ["Readme.", "x"]
    assert planned_outputs_of({"outputs": ["  a   b ", None, "c"]}) == ["a b", "c"]


def test_the_harness_counts_same_title_pairs_and_replays_2210():
    h = _harness()
    nodes = [
        {"node_key": "T1", "title": "Build", "node_type": "task", "tool": "Shell", "prompt_template": "do",
         "depends_on": [], "execution_order": 0, "planned_outputs": '["built"]'},
        {"node_key": "T2", "title": "Verify responses", "node_type": "checkpoint", "tool": "LLM",
         "prompt_template": "Verify: responses. (split from T2: Verify Palworld endpoint)", "depends_on": ["T1"],
         "execution_order": 1, "planned_outputs": None},
        {"node_key": "T3", "title": "Verify responses", "node_type": "checkpoint", "tool": "LLM",
         "prompt_template": "Verify: responses. (split from T3: Verify Media endpoints)", "depends_on": ["T1"],
         "execution_order": 2, "planned_outputs": None},
        {"node_key": "ASK", "title": "Decide later", "node_type": "decision", "tool": "LLM",
         "prompt_template": "Done when chosen.", "depends_on": ["T3"], "execution_order": 3, "planned_outputs": None},
    ]
    tasks = h.reconstruct_tasks(nodes)
    assert tasks[0]["outputs"] == ["built"]
    row = h.plan_report({"id": "j1", "title": "t"}, tasks)
    assert (row["same_title_pairs"], row["same_title_pairs_2210"]) == (1, 0)
    assert (row["no_done_when"], row["planned_outputs"], row["decisions_waiting_on_steps"]) == (3, 1, ["ASK"])


def test_title_stability_is_one_for_identical_plans_and_lower_for_drift():
    h = _harness()
    same = h.title_stability([["A", "B", "C"], ["a", "b ", "C"], ["A", "B", "C"]])
    assert same == {"runs": 3, "failed": 0, "node_counts": [3, 3, 3], "mean_title_jaccard": 1.0}
    drift = h.title_stability([["A", "B", "C", "D"], ["A", "B", "E"]])
    assert drift["node_counts"] == [4, 3] and drift["mean_title_jaccard"] == round(2 / 5, 3)


def test_a_run_with_no_plan_is_a_failure_not_perfect_stability():
    """§17.2211a — live 2026-12-06: every draw failed (no model clients) and the harness printed
    "steps=[0, 0, 0] mean title overlap=1.0", i.e. perfectly stable plans."""
    h = _harness()
    allfail = h.title_stability([[], [], []])
    assert allfail == {"runs": 3, "failed": 3, "node_counts": [0, 0, 0], "mean_title_jaccard": None}
    one_ok = h.title_stability([["A", "B"], [], ["A", "C"]])
    assert one_ok["failed"] == 1 and one_ok["mean_title_jaccard"] == round(1 / 3, 3)
    assert h.title_stability([["A"], []])["mean_title_jaccard"] is None


def test_generate_builds_the_clients_and_applies_the_stored_overrides_before_planning():
    import inspect
    h = _harness()
    src = inspect.getsource(h._generate)
    assert src.index("init_clients()") < src.index("_generate_dag_with_validator")
    assert src.index("load_overrides_into_settings(db)") < src.index("_generate_dag_with_validator")
