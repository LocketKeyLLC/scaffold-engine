"""§17.908 — a committed step whose deliverable was destroyed.

Live (session 613dd1df): the operator ran `qm destroy 106 --purge` twice, yet
T22 "Create PalWorld VM" — the step that built VM 106 — stayed `committed` for
the rest of the session, so every later step's premise ("VM 106 exists") was
silently false.

Surface, never auto-mutate: this records a `constraint` note, which §17.677
turns into a re-plan proposal the operator approves. Silently re-opening a step
on a regex match would be the §17.891 mistake.
"""
from __future__ import annotations

import pytest

from app.modules.assist_memory import find_destroyed_resources as find

pytestmark = pytest.mark.asyncio

LIVE_1376 = ('root@pve:~# qm destroy 106 --purge\n'
             '  Logical volume "vm-106-disk-0" successfully removed.\n'
             '  Logical volume "vm-106-disk-1" successfully removed.\n'
             'purging VM 106 from related configurations..')


def test_detects_the_live_destroy():
    assert find(LIVE_1376) == [{"kind": "vm", "id": "106"}]


def test_distinguishes_vm_from_container():
    assert find("root@pve:~# pct destroy 104") == [{"kind": "ct", "id": "104"}]
    assert find("root@pve:~# qm destroy 106") == [{"kind": "vm", "id": "106"}]


def test_deduplicates_repeated_ids():
    assert find("root@pve:~# qm destroy 106 --purge\nroot@pve:~# qm destroy 106 --purge") == [
        {"kind": "vm", "id": "106"}]


@pytest.mark.parametrize("benign", [
    "root@pve:~# qm config 106",
    "root@pve:~# qm stop 106",
    "I might destroy 106 later",          # prose, not a command
    "the destroy operation is dangerous",
    # §17.2533 — a QUESTION or a plan naming the command is not a destroy that happened
    "should I run qm destroy 106 first?",
    "the guide says `qm destroy 106 --purge` — is that safe?",
    "qm destroy 106 --purge",             # the bare command, not run in a shell we saw
    "",
])
def test_silent_on_non_destroy_text(benign):
    assert find(benign) == []


def test_surfaces_as_a_constraint_note_and_never_mutates_steps():
    """The §17.891 contract: an inference about plan state gets SURFACED for
    approval, never applied. No UPDATE of assist_steps/dag_nodes here."""
    import inspect
    from app.modules.assist_memory import flag_steps_for_destroyed_resources
    src = inspect.getsource(flag_steps_for_destroyed_resources)
    assert 'kind="constraint"' in src
    assert "dedupe=True" in src
    assert "UPDATE" not in src.upper().replace("UPDATED_AT", "")


def test_only_committed_steps_are_considered():
    """A pending step needs no warning — it has not claimed to have built
    anything yet."""
    import inspect
    from app.modules.assist_memory import flag_steps_for_destroyed_resources
    assert "s.status = 'committed'" in inspect.getsource(
        flag_steps_for_destroyed_resources)


def test_wired_into_the_unconditional_scribe():
    import inspect
    from app.modules.assist_memory import derive_turn_memory
    assert "flag_steps_for_destroyed_resources" in inspect.getsource(derive_turn_memory)


def test_a_destroy_beside_a_question_reads_only_the_command_that_ran():
    msg = ("before I go on — should I also run qm destroy 107?\n"
           "root@pve:~# pct destroy 104\n  Logical volume \"vm-104-disk-0\" successfully removed.\nroot@pve:~# ")
    assert find(msg) == [{"kind": "ct", "id": "104"}]


@pytest.mark.parametrize("text_,hit", [
    ("Create PalWorld VM 106", True), ("vm-106-disk-0 created", True), ("VM 106.", True), ("(106)", True),
    ("VM 1060", False), ("CT 2106", False), ("bridge 10.0.106.5", False), ("port 1106", False),
])
def test_the_step_match_is_a_whole_id(text_, hit):
    import re as _re
    from app.modules.assist_memory import resource_id_pattern
    # Python's re reads this POSIX-class pattern the same way Postgres ~* does
    assert bool(_re.search(resource_id_pattern("106"), text_, _re.I)) is hit
