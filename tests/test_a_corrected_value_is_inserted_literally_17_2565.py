"""§17.2565 — plan_reconcile inserts a corrected value literally.

The correction's NEW value (an operator's paste, a model's proposed text) was passed to re.sub as the replacement
TEMPLATE: `C:\\Users\\op` raised `re.error: bad escape \\U`, and a literal backslash-n became a newline in the task.
"""
from app.modules.plan_reconcile import plan_changes

NODES = [
    {"node_key": "T2", "status": "pending", "prompt_template": "Copy the file to /srv/data and run on port 8080."},
    {"node_key": "T3", "status": "pending", "prompt_template": "Mount /srv/data read-only; expose 8080:8080."},
]


def _apply(corrections):
    return {u["node_key"]: u["prompt_template"]
            for u in plan_changes(NODES, [], corrections, source_node_key="T1")["node_updates"]}


def test_backslashes_and_group_refs_are_inserted_literally():
    out = _apply([{"kind": "path", "old": "/srv/data", "new": r"C:\Users\op\n\d\1"}])
    assert set(out) == {"T2", "T3"}
    for txt in out.values():
        body = txt.split("\n\n")[0]
        assert r"C:\Users\op\n\d\1" in body and "\n" not in body


def test_a_port_correction_keeps_the_container_side_and_is_literal():
    out = _apply([{"kind": "port", "old": "8080", "new": r"9\1"}])
    assert r"9\1:8080" in out["T3"].split("\n\n")[0]
    assert r"on port 9\1" in out["T2"]
