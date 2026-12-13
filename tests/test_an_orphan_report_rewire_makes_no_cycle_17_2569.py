"""§17.2569/§17.2570 — wire_orphan_terminal_nodes rewires only a depless LEAF with a reporting name, never a root
that other steps depend on (that made a cycle and break_cycles then dropped a real planner edge); the reporting
stems match their endings ("Verify …", "Summarize …", "Validate …")."""
from app.modules.dag_generator import _TERMINAL_REPORT_RE, _has_cycle, wire_orphan_terminal_nodes


def _t(i, name, deps=()):
    return {"id": i, "name": name, "depends_on": list(deps)}


def test_a_depless_root_with_dependents_is_untouched():
    tasks = [_t("T1", "Install the stack"), _t("T2", "Review the network layout"),
             _t("T3", "Configure DNS", ["T2"]), _t("T4", "Start services", ["T1", "T3"])]
    assert wire_orphan_terminal_nodes(tasks) == []
    assert tasks[1]["depends_on"] == [] and not _has_cycle(tasks)


def test_a_depless_report_leaf_is_wired_after_the_build():
    tasks = [_t("T1", "Install the stack"), _t("T2", "Configure DNS", ["T1"]),
             _t("T3", "Summarize the build"), _t("T4", "Verify Pi-hole DNS answers")]
    assert sorted(wire_orphan_terminal_nodes(tasks)) == ["T3", "T4"]
    assert tasks[2]["depends_on"] == ["T2"] and tasks[3]["depends_on"] == ["T2"]
    assert not _has_cycle(tasks)


def test_reporting_stems_match_their_endings():
    for name in ("Verify Pi-hole DNS", "Summarize the build", "Validate entire build", "Document setup",
                 "Reviewing results", "Final report"):
        assert _TERMINAL_REPORT_RE.search(name), name
    for name in ("Install Docker", "Configure the reverse proxy"):
        assert not _TERMINAL_REPORT_RE.search(name), name
