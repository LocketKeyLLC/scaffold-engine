"""§17.2290 — one shared word carries a fact when it NAMES the step's subject: it is in
the step's title, it is written as a name ("Install Jellyfin", vmbr1, "LXC 203 (radarr)"),
and it is rare in the ledger. "Install Jellyfin" used to get none of the Jellyfin
container's facts, since one shared word was never enough (§17.2289)."""
from app.modules.operator_steps import relevant_facts

_LEDGER = [
    "Inside LXC container 201 (jellyfin), apt-get update now succeeds and fetches from the vendor repo",
    "LXC 203 (radarr) is running: 2 cores, 1024MB memory, net0 eth0 on vmbr1",
    "Inside LXC container 211 (control-panel), /opt/control-panel-backend/server does not exist",
    "On the Proxmox host, nvidia-smi is not installed ('command not found')",
    "The Proxmox host reboots at 02:00 from cron",
    "Proxmox firewall status is enabled on the host",
]


def _step(title, description=""):
    return {"node_key": "T1", "title": title, "description": description, "prompt_template": ""}


def test_the_name_in_the_title_carries_its_facts():
    assert any("(jellyfin)" in f for f in relevant_facts(_step("Install Jellyfin"), _LEDGER))
    assert any("(radarr)" in f for f in relevant_facts(_step("Make Radarr drive the download client"), _LEDGER))
    assert any("vmbr1" in f for f in relevant_facts(_step("Set vmbr1 bridge-ports to enp3s0"), _LEDGER))


def test_a_name_only_in_the_body_is_not_enough():
    s = _step("Verify the guest agent responds", "Run qm agent ping; the Jellyfin page is not part of this.")
    assert relevant_facts(s, _LEDGER) == []


def test_a_name_in_many_facts_says_nothing_about_the_step():
    # "Proxmox" is in 3 of 6 facts (over a tenth): a step about the Proxmox host gets none of them on that word alone
    assert relevant_facts(_step("Install the GPU driver on the Proxmox host"), _LEDGER) == []


def test_an_ordinary_word_in_the_title_is_not_a_name():
    # "server" is in one fact, but neither text writes it as a name
    assert relevant_facts(_step("Restart server"), _LEDGER) == []


def test_a_title_name_ranks_below_a_shared_machine():
    out = relevant_facts(_step("Install Jellyfin", "Then check what container 211 holds."), _LEDGER)
    assert out[0].startswith("Inside LXC container 211") and any("(jellyfin)" in f for f in out[1:])
